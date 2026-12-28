"""Tests for PrmDpWriter product decoding (fprime_gds.common.dp.prm_dp) and the `fprime-dp prm` command

The data products are built here, byte for byte as Svc::PrmDpWriter writes them: an EntryContainer holding
EntryRecords, each a U8 array of the serialized FwPrmIdType followed by the serialized parameter value.
dictionary.json is a small hand-made dictionary, so these tests do not depend on a deployment dictionary.
"""

import json
import struct
import sys
from pathlib import Path
from unittest import mock

import pytest

from fprime_gds.common.dp.common import ChecksumConfig, calculate_crc32, get_dp_header_type
from fprime_gds.common.dp.prm_dp import PrmDpDecoder, find_data_products, merge_entries
from fprime_gds.common.models.dictionaries import Dictionaries
from fprime_gds.common.models.serialize.numerical_types import U8Type, U16Type, U32Type
from fprime_gds.common.utils.cleanup import globals_cleanup
from fprime_gds.common.utils.config_manager import ConfigManager
from fprime_gds.executables.data_products import main

DICTIONARY_PATH = Path(__file__).parent / "dictionary.json"
PRM_CONTAINER_ID = 0
PRM_RECORD_ID = 0
OTHER_CONTAINER_ID = 4096
OTHER_RECORD_ID = 4096

THRESHOLD, OFFSET, RATE, ENABLED, MODE, GAINS, LIMITS, LABEL = 0x100, 0x101, 0x102, 0x103, 0x104, 0x105, 0x106, 0x200


@pytest.fixture
def dictionaries():
    globals_cleanup()
    yield Dictionaries.load_dictionaries_into_config(str(DICTIONARY_PATH))
    globals_cleanup()


def entry_record(prm_id, value_bytes, record_id=PRM_RECORD_ID):
    """One EntryRecord as written in the product: record id, U8 array size, parameter ID, value bytes"""
    data = struct.pack(">I", prm_id) + value_bytes
    return struct.pack(">I", record_id) + struct.pack(">H", len(data)) + data


def u32(value):
    return struct.pack(">I", value)


def product(*records, container_id=PRM_CONTAINER_ID, seconds=100, useconds=0, break_header_crc=False,
            break_data_crc=False):
    """A complete data product file: header, records, data CRC"""
    data = b"".join(records)
    config = ConfigManager()
    header_bytes = (
        config.get_type("FwPacketDescriptorType")(0).serialize()
        + U32Type(container_id).serialize()
        + config.get_type("FwDpPriorityType")(10).serialize()
        + U16Type(0).serialize()  # time base
        + U8Type(0).serialize()  # time context
        + U32Type(seconds).serialize()
        + U32Type(useconds).serialize()
        + config.get_type("Fw.DpCfg.ProcType").REP_TYPE(0).serialize()
        + b"\x00" * config.get_constant("Fw.DpCfg.CONTAINER_USER_DATA_SIZE")
        + config.get_type("Fw.DpState")("UNTRANSMITTED").serialize()
        + U16Type(len(data)).serialize()
        + U32Type(0).serialize()
    )
    assert len(header_bytes) == get_dp_header_type()().getMaxSize()
    header_crc = calculate_crc32(header_bytes[:-ChecksumConfig.CHECKSUM_LEN]) ^ (0xFF if break_header_crc else 0)
    data_crc = calculate_crc32(data) ^ (0xFF if break_data_crc else 0)
    return (header_bytes[:-ChecksumConfig.CHECKSUM_LEN] + U32Type(header_crc).serialize() + data
            + U32Type(data_crc).serialize())


def write(directory, name, data):
    path = directory / name
    path.write_bytes(data)
    return path


def sample_product(**kwargs):
    """A scalar, a signed, a float, a bool, an enum, an array, a struct and a string"""
    return product(
        entry_record(THRESHOLD, u32(1500)),
        entry_record(OFFSET, struct.pack(">h", -20)),
        entry_record(RATE, struct.pack(">f", 2.5)),
        entry_record(ENABLED, b"\xff"),
        entry_record(MODE, b"\x02"),
        entry_record(GAINS, struct.pack(">fff", 1.0, 2.0, 3.0)),
        entry_record(LIMITS, struct.pack(">hh", -5, 5)),
        entry_record(LABEL, struct.pack(">H", 5) + b"alpha"),
        **kwargs,
    )


def values(entries):
    return {entry.template.get_full_name(): entry.value for entry in entries}


class TestDecodeFile:
    def test_decodes_every_type(self, dictionaries, tmp_path):
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_0_1.fdp", sample_product()))
        assert result.is_prm_dp and result.ok
        found = values(result.entries)
        assert found["sensor.THRESHOLD"] == 1500
        assert found["sensor.OFFSET"] == -20
        assert found["sensor.RATE"] == pytest.approx(2.5)
        assert found["sensor.ENABLED"] is True
        assert found["sensor.MODE"] == "AUTO"
        assert found["ctrl.LABEL"] == "alpha"
        # Arrays and structs are in to_jsonable form here; the output formatters flatten them
        assert found["sensor.GAINS"]["values"] == [1.0, 2.0, 3.0]
        assert found["sensor.LIMITS"]["low"]["value"] == -5

    def test_carries_container_time_and_source(self, dictionaries, tmp_path):
        data = product(entry_record(THRESHOLD, u32(1)), seconds=777, useconds=42)
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_0_777.fdp", data))
        assert (result.entries[0].seconds, result.entries[0].useconds) == (777, 42)
        assert result.entries[0].source == "Dp_0_777.fdp"

    def test_other_product_is_skipped_without_warning(self, dictionaries, tmp_path):
        data = product(struct.pack(">I", OTHER_RECORD_ID) + u32(5), container_id=OTHER_CONTAINER_ID)
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_4096_1.fdp", data))
        assert not result.is_prm_dp
        assert result.entries == [] and result.warnings == [] and result.error is None

    def test_unreadable_file_is_an_error(self, dictionaries, tmp_path):
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_0_1.fdp", b"\x00\x01"))
        assert result.error is not None and not result.ok

    def test_instance_name_selects_the_writer(self, dictionaries, tmp_path):
        path = write(tmp_path, "Dp_0_1.fdp", product(entry_record(THRESHOLD, u32(1))))
        assert PrmDpDecoder(dictionaries, instance="prmDpWriter").decode_file(path).is_prm_dp
        assert not PrmDpDecoder(dictionaries, instance="somethingElse").decode_file(path).is_prm_dp


class TestBestEffort:
    def test_data_crc_failure_is_reported_and_values_still_decoded(self, dictionaries, tmp_path):
        path = write(tmp_path, "Dp_0_1.fdp", sample_product(break_data_crc=True))
        result = PrmDpDecoder(dictionaries).decode_file(path)
        assert any("CRC mismatch in Data" in warning for warning in result.warnings)
        assert not result.ok and result.error is None
        assert values(result.entries)["sensor.THRESHOLD"] == 1500
        assert len(result.entries) == 8

    def test_header_crc_failure_is_reported_and_values_still_decoded(self, dictionaries, tmp_path):
        path = write(tmp_path, "Dp_0_1.fdp", sample_product(break_header_crc=True))
        result = PrmDpDecoder(dictionaries).decode_file(path)
        assert any("CRC mismatch in Header" in warning for warning in result.warnings)
        assert len(result.entries) == 8

    def test_unknown_parameter_id_is_reported_and_the_rest_decoded(self, dictionaries, tmp_path):
        data = product(entry_record(0x999, u32(1)), entry_record(THRESHOLD, u32(7)))
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_0_1.fdp", data))
        assert any("0x999" in warning and "not in the dictionary" in warning for warning in result.warnings)
        assert values(result.entries) == {"sensor.THRESHOLD": 7}

    def test_short_value_is_reported_and_the_rest_decoded(self, dictionaries, tmp_path):
        data = product(entry_record(THRESHOLD, b"\x00\x01"), entry_record(OFFSET, struct.pack(">h", 3)))
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_0_1.fdp", data))
        assert any("sensor.THRESHOLD" in warning for warning in result.warnings)
        assert values(result.entries) == {"sensor.OFFSET": 3}

    def test_long_value_is_kept_but_flagged(self, dictionaries, tmp_path):
        data = product(entry_record(OFFSET, struct.pack(">h", 3) + b"\x00\x00"))
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_0_1.fdp", data))
        assert any("dictionary may not match" in warning for warning in result.warnings)
        assert values(result.entries) == {"sensor.OFFSET": 3}
        assert result.entries[0].notes == ["size mismatch"]

    def test_record_too_short_for_an_id_is_reported(self, dictionaries, tmp_path):
        short = struct.pack(">I", PRM_RECORD_ID) + struct.pack(">H", 2) + b"\x00\x01"
        result = PrmDpDecoder(dictionaries).decode_file(write(tmp_path, "Dp_0_1.fdp", product(short)))
        assert any("too short" in warning for warning in result.warnings)
        assert result.entries == []


class TestMerge:
    def make(self, dictionaries, tmp_path):
        decoder = PrmDpDecoder(dictionaries)
        first = decoder.decode_file(write(tmp_path, "Dp_0_100.fdp", product(
            entry_record(THRESHOLD, u32(1)), entry_record(OFFSET, struct.pack(">h", 1)), seconds=100)))
        second = decoder.decode_file(write(tmp_path, "Dp_0_200.fdp", product(
            entry_record(THRESHOLD, u32(2)), seconds=200)))
        return first, second

    def test_latest_value_wins_and_result_is_sorted_by_id(self, dictionaries, tmp_path):
        first, second = self.make(dictionaries, tmp_path)
        merged = merge_entries([second, first])  # input order does not matter
        assert [entry.template.get_id() for entry in merged] == [THRESHOLD, OFFSET]
        assert values(merged) == {"sensor.THRESHOLD": 2, "sensor.OFFSET": 1}

    def test_keep_all_orders_by_time(self, dictionaries, tmp_path):
        first, second = self.make(dictionaries, tmp_path)
        merged = merge_entries([second, first], keep_all=True)
        assert [(entry.template.get_name(), entry.value, entry.seconds) for entry in merged] == [
            ("THRESHOLD", 1, 100), ("OFFSET", 1, 100), ("THRESHOLD", 2, 200)]

    def test_find_data_products_ignores_other_files(self, tmp_path):
        for name in ("b.fdp", "a.fdp", "c.bin", "d.txt"):
            (tmp_path / name).write_bytes(b"")
        (tmp_path / "e.fdp").mkdir()
        assert [path.name for path in find_data_products(tmp_path)] == ["a.fdp", "b.fdp"]


class TestCommand:
    def run(self, *args, capsys):
        with mock.patch.object(sys, "argv", ["fprime-dp", "prm", "-d", str(DICTIONARY_PATH), *map(str, args)]):
            code = main()
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    @pytest.fixture(autouse=True)
    def clean(self):
        globals_cleanup()
        yield
        globals_cleanup()

    @pytest.fixture
    def directory(self, tmp_path):
        # The product builder needs the dictionary types loaded
        Dictionaries.load_dictionaries_into_config(str(DICTIONARY_PATH))
        write(tmp_path, "Dp_0_100.fdp", product(
            entry_record(THRESHOLD, u32(1)), entry_record(GAINS, struct.pack(">fff", 1.0, 2.0, 3.0)), seconds=100))
        write(tmp_path, "Dp_0_200.fdp", product(entry_record(THRESHOLD, u32(2)), seconds=200))
        write(tmp_path, "Dp_4096_300.fdp",
              product(struct.pack(">I", OTHER_RECORD_ID) + u32(5), container_id=OTHER_CONTAINER_ID))
        globals_cleanup()
        return tmp_path

    def test_directory_table(self, directory, capsys):
        code, out, err = self.run("-B", directory, capsys=capsys)
        assert code == 0
        assert "sensor.THRESHOLD" in out and "sensor.GAINS" in out
        assert "other" not in out  # the other product is skipped silently
        assert "2 PrmDpWriter data products decoded, 1 other files skipped" in err

    def test_directory_json_is_the_prm_write_form(self, directory, capsys):
        code, out, _ = self.run("-B", directory, "-f", "json", capsys=capsys)
        document = json.loads(out)
        assert code == 0
        assert document["parameters"] == {"sensor": {"THRESHOLD": 2, "GAINS": [1.0, 2.0, 3.0]}}
        assert [item["status"] for item in document["files"]] == ["ok", "ok"]

    def test_all_lists_every_occurrence(self, directory, capsys):
        _, out, _ = self.run("-B", directory, "-f", "json", "--all", capsys=capsys)
        entries = json.loads(out)["entries"]
        assert [(entry["name"], entry["value"], entry["seconds"]) for entry in entries] == [
            ("THRESHOLD", 1, 100), ("GAINS", [1.0, 2.0, 3.0], 100), ("THRESHOLD", 2, 200)]
        assert entries[0]["source"] == "Dp_0_100.fdp"

    def test_crc_failure_is_in_the_output_and_values_are_still_there(self, tmp_path, capsys):
        Dictionaries.load_dictionaries_into_config(str(DICTIONARY_PATH))
        write(tmp_path, "Dp_0_1.fdp", product(entry_record(THRESHOLD, u32(9)), break_data_crc=True))
        globals_cleanup()
        code, out, _ = self.run("-B", tmp_path, capsys=capsys)
        assert code == 1
        assert "sensor.THRESHOLD" in out and "9" in out
        assert "1 problem(s) found" in out and "CRC mismatch in Data" in out

        code, out, _ = self.run("-B", tmp_path, "-f", "json", capsys=capsys)
        document = json.loads(out)
        assert document["parameters"] == {"sensor": {"THRESHOLD": 9}}
        assert document["files"][0]["status"] == "warning"

    def test_single_file_and_output_file(self, directory, tmp_path, capsys):
        output = tmp_path / "out" / "params.json"
        output.parent.mkdir()
        code, out, _ = self.run("-b", directory / "Dp_0_200.fdp", "-f", "json", "-o", output, capsys=capsys)
        assert code == 0 and "Wrote" in out
        assert json.loads(output.read_text())["parameters"] == {"sensor": {"THRESHOLD": 2}}

    def test_empty_directory(self, tmp_path, capsys):
        code, _, err = self.run("-B", tmp_path, capsys=capsys)
        assert code == 1 and "No .fdp files" in err
