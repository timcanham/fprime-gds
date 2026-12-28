"""
fprime_gds.common.dp.prm_dp: decode Svc.PrmDpWriter data products into parameter values

Svc.PrmDpWriter writes a snapshot of parameter values as one or more EntryContainer data products. Each
EntryRecord is a U8 array holding an FwPrmIdType parameter ID followed by the raw serialized parameter value, with
no type information. This module recovers the values by looking each ID up in the parameter section of the same
JSON dictionary.

A snapshot can span several containers, and a deployment can request several snapshots, so a directory of products
is merged: entries are ordered by container time, and by default only the latest value of each parameter is kept.

Decoding is best effort. A CRC failure, an unknown parameter ID or a value that does not match its dictionary type
is recorded as a warning on the result and decoding carries on with what can be read.
"""
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fprime_gds.common.dp.decoder import CRCError, DataProductDecoder
from fprime_gds.common.loaders.prm_json_loader import PrmJsonLoader
from fprime_gds.common.models.dictionaries import Dictionaries
from fprime_gds.common.models.serialize.array_type import ArrayType
from fprime_gds.common.models.serialize.serializable_type import SerializableType
from fprime_gds.common.templates.prm_template import PrmTemplate
from fprime_gds.common.tools.params import params_to_json
from fprime_gds.common.utils.config_manager import ConfigManager

# Names of the PrmDpWriter data product definitions, without the component instance prefix
RECORD_SUFFIX = ".EntryRecord"
CONTAINER_SUFFIX = ".EntryContainer"
# Instance names are project choices, so a PrmDpWriter instance is recognized by this text, case-insensitively
DEFAULT_INSTANCE_TEXT = "prmdpwriter"
# Serialized size of FwPrmIdType when the dictionary does not define it (see fprime_gds.common.tools.params)
DEFAULT_PRM_ID_SIZE = 4


@dataclass
class PrmEntry:
    """One parameter value read from one container"""

    template: PrmTemplate
    value: Any
    seconds: int
    useconds: int
    source: str
    notes: List[str] = field(default_factory=list)

    @property
    def time(self) -> Tuple[int, int]:
        return self.seconds, self.useconds


@dataclass
class PrmDpFile:
    """The outcome of reading one file"""

    path: Path
    is_prm_dp: bool = False  # false: a valid file that is not a PrmDpWriter product, skipped silently
    entries: List[PrmEntry] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    error: Optional[str] = None  # set when no entries could be read at all

    @property
    def ok(self) -> bool:
        return self.error is None and not self.warnings


class PrmDpDecoder:
    """Decodes PrmDpWriter data products into parameter values.

    Assumes the dictionary has been loaded into the ConfigManager (see Dictionaries.load_dictionaries_into_config).
    """

    def __init__(self, dictionaries: Dictionaries, instance: Optional[str] = None):
        """
        Args:
            dictionaries: loaded dictionaries, which must come from a file that has a parameters section
            instance: exact name of the PrmDpWriter component instance, for projects whose instance name does not
                      contain "PrmDpWriter"
        """
        self.dictionaries = dictionaries
        path = str(Path(dictionaries.dictionary_path).resolve())
        self.prm_id_dict: Dict[int, PrmTemplate] = PrmJsonLoader(path).construct_dicts(None)[0]
        self.record_ids = {
            template.get_id() for name, template in dictionaries.dp_record_id.items()
            if self._is_prm_dp_name(template.get_name(), RECORD_SUFFIX, instance)
        }
        self.container_ids = {
            template.get_id() for template in dictionaries.dp_container_id.values()
            if self._is_prm_dp_name(template.get_name(), CONTAINER_SUFFIX, instance)
        }
        try:
            self.prm_id_size = ConfigManager().get_type("FwPrmIdType").getSize()
        except Exception:
            self.prm_id_size = DEFAULT_PRM_ID_SIZE

    @staticmethod
    def _is_prm_dp_name(name: str, suffix: str, instance: Optional[str]) -> bool:
        """True if name is <instance><suffix> for a PrmDpWriter instance"""
        if not name.endswith(suffix):
            return False
        owner = name[: -len(suffix)]
        if instance is not None:
            return owner == instance
        return DEFAULT_INSTANCE_TEXT in owner.rsplit(".", 1)[-1].lower()

    def decode_file(self, path: Path) -> PrmDpFile:
        """Decode one data product file. Never raises: problems are reported on the returned object"""
        result = PrmDpFile(path=path)
        try:
            # The header alone says whether this is a PrmDpWriter product, so other products are skipped cheaply
            with open(path, "rb") as handle:
                header = DataProductDecoder(self.dictionaries, str(path), validate_crc=False).decode_header(handle)
            container_id = header.to_jsonable()["Id"]["value"]
        except Exception as error:
            result.error = f"cannot read data product header: {error}"
            return result
        if container_id not in self.container_ids:
            return result
        result.is_prm_dp = True

        try:
            try:
                decoded = DataProductDecoder(self.dictionaries, str(path), validate_crc=True).decode()
            except CRCError as error:
                result.warnings.append(f"{error}; values decoded anyway and may be wrong")
                decoded = DataProductDecoder(self.dictionaries, str(path), validate_crc=False).decode()
        except Exception as error:
            result.error = f"cannot decode data product: {error}"
            return result

        time = decoded["Header"]["Time"]
        seconds, useconds = time["seconds"], time["microseconds"]
        for record in decoded["Records"]:
            if record["Record"]["record_id"] not in self.record_ids:
                result.warnings.append(f"record {record['Record']['record_name']} is not a PrmDpWriter record, ignored")
                continue
            self._decode_entry(bytes(record["Data"]["values"]), seconds, useconds, result)
        return result

    def _decode_entry(self, data: bytes, seconds: int, useconds: int, result: PrmDpFile):
        """Turn one EntryRecord payload into a PrmEntry, or a warning when it cannot be"""
        source = result.path.name
        if len(data) < self.prm_id_size:
            result.warnings.append(f"record of {len(data)} bytes is too short to hold a parameter ID")
            return
        prm_id = int.from_bytes(data[: self.prm_id_size], byteorder="big")
        payload = data[self.prm_id_size:]
        template = self.prm_id_dict.get(prm_id)
        if template is None:
            result.warnings.append(f"parameter ID {prm_id:#x} is not in the dictionary, value bytes {payload.hex()}")
            return

        instance = template.prm_type_obj()
        try:
            instance.deserialize(payload, 0)
            size = instance.getSize()
        except Exception as error:
            result.warnings.append(f"{template.get_full_name()} ({prm_id:#x}) does not decode as "
                                   f"{template.prm_type_obj.__name__}: {error}")
            return
        notes = []
        if size != len(payload):
            message = (f"{template.get_full_name()} ({prm_id:#x}) is {len(payload)} bytes but "
                       f"{template.prm_type_obj.__name__} is {size}; the dictionary may not match the flight software")
            result.warnings.append(message)
            notes.append("size mismatch")
        if isinstance(instance, (ArrayType, SerializableType)):
            value = instance.to_jsonable()
        else:
            value = instance.val
        result.entries.append(PrmEntry(template, value, seconds, useconds, source, notes))


def find_data_products(directory: Path) -> List[Path]:
    """Every .fdp file in the directory, in name order"""
    return sorted(path for path in directory.glob("*.fdp") if path.is_file())


def merge_entries(files: Iterable[PrmDpFile], keep_all: bool = False) -> List[PrmEntry]:
    """Order the entries of every file by container time, then by file name and position.

    By default only the latest value of each parameter ID is kept, and the result is sorted by parameter ID.
    """
    ordered = [
        entry
        for position, entry in sorted(
            ((index, entry) for file in files for index, entry in enumerate(file.entries)),
            key=lambda item: (item[1].time, item[1].source, item[0]),
        )
    ]
    if keep_all:
        return ordered
    latest: Dict[int, PrmEntry] = {}
    for entry in ordered:
        latest[entry.template.get_id()] = entry
    return sorted(latest.values(), key=lambda entry: entry.template.get_id())


def entries_to_prm_json(entries: List[PrmEntry]) -> dict:
    """The {component: {parameter: value}} form that fprime-prm-write reads"""
    return params_to_json([(entry.template, entry.value) for entry in entries])


def entries_to_list(entries: List[PrmEntry]) -> List[dict]:
    """One JSON object per entry, with its provenance, for output that keeps every occurrence"""
    return [
        {
            "id": entry.template.get_id(),
            "component": entry.template.get_comp_name(),
            "name": entry.template.get_name(),
            "type": entry.template.prm_type_obj.__name__.replace("Type", ""),
            "value": entries_to_prm_json([entry])[entry.template.get_comp_name()][entry.template.get_name()],
            "seconds": entry.seconds,
            "microseconds": entry.useconds,
            "source": entry.source,
            "notes": entry.notes,
        }
        for entry in entries
    ]


def entries_to_table(entries: List[PrmEntry], show_source: bool = False) -> str:
    """A fixed-width table of the entries"""
    headers = ["Parameter", "ID", "Type", "Value"]
    if show_source:
        headers += ["Time", "File"]
    headers.append("Notes")
    rows = []
    for entry in entries:
        value = entries_to_prm_json([entry])[entry.template.get_comp_name()][entry.template.get_name()]
        row = [
            entry.template.get_full_name(),
            f"{entry.template.get_id():#x}",
            entry.template.prm_type_obj.__name__.replace("Type", ""),
            str(value),
        ]
        if show_source:
            row += [f"{entry.seconds}.{entry.useconds:06d}", entry.source]
        row.append(", ".join(entry.notes))
        rows.append(row)
    widths = [max(len(headers[column]), *(len(row[column]) for row in rows)) if rows else len(headers[column])
              for column in range(len(headers))]
    lines = ["  ".join(text.ljust(width) for text, width in zip(row, widths)).rstrip() for row in [headers] + rows]
    return "\n".join(lines)


def files_to_report(files: List[PrmDpFile]) -> List[dict]:
    """Per-file status for the files that were PrmDpWriter products or could not be read"""
    return [
        {"file": str(file.path), "status": "error" if file.error else ("warning" if file.warnings else "ok"),
         "error": file.error, "warnings": file.warnings}
        for file in files if file.is_prm_dp or file.error
    ]


def format_output(files: List[PrmDpFile], entries: List[PrmEntry], output_format: str, keep_all: bool) -> str:
    """The text written for the files and merged entries.

    json: {"parameters": {component: {parameter: value}}, "files": [...]}, where "parameters" is the form
          fprime-prm-write reads. With keep_all, "entries" lists every occurrence instead of "parameters".
    table: the entries, then every problem found, so that a damaged file is visible in the output itself.
    """
    report = files_to_report(files)
    if output_format == "json":
        document = {"entries": entries_to_list(entries)} if keep_all else {"parameters": entries_to_prm_json(entries)}
        document["files"] = report
        return json.dumps(document, indent=2)
    lines = [entries_to_table(entries, show_source=keep_all)] if entries else ["No parameter values found"]
    problems = [(item["file"], text) for item in report for text in ([item["error"]] if item["error"] else []) + item["warnings"]]
    if problems:
        lines += ["", f"{len(problems)} problem(s) found:"] + [f"  {Path(name).name}: {text}" for name, text in problems]
    return "\n".join(lines)
