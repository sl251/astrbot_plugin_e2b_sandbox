import asyncio
import os
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch
import unittest

from helpers import Event, FakeSDK, Query, State, TestDirectory, load_main

main = load_main()


class ExportIndexTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeSDK.reset()
        self.directory = TestDirectory()
        self.addCleanup(self.directory.cleanup)
        context = types.SimpleNamespace(add_llm_tools=lambda *tools: None)
        for name, value in (
            ("get_astrbot_data_path", lambda: self.directory.name),
            ("AsyncSandbox", FakeSDK), ("SandboxQuery", Query), ("SandboxState", State),
        ):
            patcher = patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.plugin = main.Main(context, {"e2b_api_key": "mock", "enable_user_whitelist": False})
        self.plugin._start_maintenance = lambda: None
        self.addAsyncCleanup(self.plugin.terminate)
        self.event = Event()
        self.plugin._collect_generated_files = AsyncMock(return_value=[])

    def export(self, remote, data):
        return (remote.rsplit("/", 1)[-1], data, remote, len(data),
                self.plugin._build_file_signature(remote, data))

    async def run_with_output(self, code, *files):
        self.plugin._collect_generated_files.return_value = files
        return await self.plugin.run_python_code(self.event, code)

    async def test_cross_run_history_and_no_outputs_or_errors_do_not_clear_it(self):
        first = self.export("/home/user/report.csv", b"a,b\n1,2\n")
        second = self.export("/home/user/chart.png", b"png-mock")
        await self.run_with_output("print(1)", first)
        second_run = await self.run_with_output("print(2)", second)
        self.assertIn("chart.png", second_run)
        self.assertNotIn("report.csv", second_run)
        no_output = await self.run_with_output("print(3)")
        self.assertNotIn("Generated files cached", no_output)

        box = next(iter(FakeSDK.boxes.values()))
        box.run_code = AsyncMock(return_value=types.SimpleNamespace(
            results=[], text="", error=types.SimpleNamespace(name="ZeroDivisionError", value="division by zero")
        ))
        error = await self.run_with_output("1/0", self.export(first[2], b"incomplete"))
        self.assertIn("EXECUTION ERROR", error)
        self.assertNotIn("Generated files cached", error)

        other = Event("other")
        self.assertIn("No generated files", await self.plugin.e2b_list_files(other))
        self.assertIn("No generated files", await self.plugin.e2b_send_file(other, file_name="report.csv"))
        self.assertFalse(other.sent)
        listing = await self.plugin.e2b_list_files(self.event)
        self.assertIn("report.csv", listing)
        self.assertIn("chart.png", listing)
        before = FakeSDK.connect_count
        result = await self.plugin.e2b_send_file(self.event, file_name="report.csv")
        self.assertIn("Sent file", result)
        self.assertEqual(Path(self.event.sent[-1][0].file).read_bytes(), first[1])
        self.assertEqual(FakeSDK.connect_count, before)

    async def test_newest_export_by_path_and_same_basename_in_another_directory(self):
        original = self.export("/home/user/a/report.csv", b"old")
        sibling = self.export("/home/user/b/report.csv", b"other")
        new = self.export(original[2], b"new")
        await self.run_with_output("print(1)", original)
        self.assertIn("Sent file", await self.plugin.e2b_send_file(self.event, file_name="report.csv"))
        await self.run_with_output("print(2)", sibling)
        await self.run_with_output("print(3)", new)
        listing = await self.plugin.e2b_list_files(self.event)
        self.assertEqual(listing.count(original[2]), 1)
        self.assertEqual(listing.count(sibling[2]), 1)
        self.assertIn("1. report_1.csv", listing)
        self.assertIn("2. report.csv", listing)
        for export in (new, sibling):
            result = await self.plugin.e2b_send_file(self.event, file_name=export[2])
            self.assertIn("Sent file", result)
            self.assertEqual(Path(self.event.sent[-1][0].file).read_bytes(), export[1])

        await self.run_with_output("print(4)", original)
        self.assertIn("Sent file", await self.plugin.e2b_send_file(self.event, file_name="report.csv"))
        self.assertEqual(Path(self.event.sent[-1][0].file).read_bytes(), original[1])

    async def test_stale_cache_cannot_refer_to_another_sessions_file(self):
        remote = "/home/user/report.csv"
        await self.run_with_output("print(1)", self.export(remote, b"first"))
        prior = self.plugin.generated_files[self.event.unified_msg_origin][0]
        Path(prior["local_path"]).unlink()
        other = Event("other")
        self.plugin._collect_generated_files.return_value = [self.export(remote, b"second")]
        await self.plugin.run_python_code(other, "print(2)")
        self.assertIn("No generated files", await self.plugin.e2b_list_files(self.event))
        self.assertFalse(self.event.sent)
        self.assertIn("Sent file", await self.plugin.e2b_send_file(other, file_name="report.csv"))
        self.assertEqual(other.sent[-1][0].name, "report.csv")
        self.assertEqual(Path(other.sent[-1][0].file).read_bytes(), b"second")

    async def test_expired_and_missing_files_are_filtered_before_index_selection(self):
        expired, missing, live = (
            self.export("/home/user/" + name + ".csv", name.encode())
            for name in ("expired", "missing", "live")
        )
        await self.run_with_output("print(1)", expired, missing, live)
        entries = {item["remote_path"]: Path(item["local_path"])
                   for item in self.plugin.generated_files[self.event.unified_msg_origin]}
        old_time = time.time() - 25 * 3600
        os.utime(entries[expired[2]], (old_time, old_time))
        entries[missing[2]].unlink()
        listing = await self.plugin.e2b_list_files(self.event)
        self.assertNotIn("expired.csv", listing)
        self.assertNotIn("missing.csv", listing)
        self.assertIn("1. live.csv", listing)
        self.assertIn("Sent file", await self.plugin.e2b_send_file(self.event, file_index=1))
        self.assertEqual(Path(self.event.sent[-1][0].file).read_bytes(), live[1])

    async def test_concurrent_same_basename_gets_distinct_local_files(self):
        exports = await asyncio.gather(
            asyncio.to_thread(self.plugin._write_export_file, "report.csv", b"first"),
            asyncio.to_thread(self.plugin._write_export_file, "report.csv", b"second"),
        )
        self.assertNotEqual(*exports)
        self.assertEqual([path.read_bytes() for path in exports], [b"first", b"second"])
