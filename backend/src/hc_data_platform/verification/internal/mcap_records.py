"""Low-level MCAP framing constants, record structs, and stream cursors."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from ..models import VerificationCode, VerificationFinding
from ..ports import ReadableBinaryStream

MCAP_MAGIC = b"\x89MCAP0\r\n"

HEADER = 0x01
FOOTER = 0x02
SCHEMA = 0x03
CHANNEL = 0x04
MESSAGE = 0x05
CHUNK = 0x06
MESSAGE_INDEX = 0x07
CHUNK_INDEX = 0x08
ATTACHMENT = 0x09
ATTACHMENT_INDEX = 0x0A
STATISTICS = 0x0B
METADATA = 0x0C
METADATA_INDEX = 0x0D
SUMMARY_OFFSET = 0x0E
DATA_END = 0x0F

_SUMMARY_RECORDS = {SCHEMA, CHANNEL, CHUNK_INDEX, ATTACHMENT_INDEX, METADATA_INDEX, STATISTICS}
_INDEX_RECORDS = {MESSAGE_INDEX, CHUNK_INDEX, ATTACHMENT_INDEX, METADATA_INDEX, SUMMARY_OFFSET}
_KNOWN_COMPRESSIONS = {"zstd", "lz4"}


class _MalformedMcap(Exception):
    def __init__(self, code: VerificationCode, message: str, offset: int) -> None:
        super().__init__(message)
        self.code = code
        self.offset = offset


@dataclass(frozen=True, slots=True)
class _Schema:
    schema_id: int
    name: str
    encoding: str
    data: bytes


@dataclass(frozen=True, slots=True)
class _Channel:
    channel_id: int
    schema_id: int
    topic: str
    message_encoding: str


@dataclass(slots=True)
class _TopicState:
    channel_ids: set[int] = field(default_factory=set)
    message_count: int = 0
    log_time_min_ns: int | None = None
    log_time_max_ns: int | None = None
    sample: bytes | None = None
    sample_channel_id: int | None = None
    decode_checked: bool = False
    decodable: bool | None = None

    def observe(self, channel_id: int, log_time_ns: int, data: memoryview) -> None:
        self.message_count += 1
        self.log_time_min_ns = (
            log_time_ns if self.log_time_min_ns is None else min(self.log_time_min_ns, log_time_ns)
        )
        self.log_time_max_ns = (
            log_time_ns if self.log_time_max_ns is None else max(self.log_time_max_ns, log_time_ns)
        )
        if self.sample is None:
            self.sample = data.tobytes()
            self.sample_channel_id = channel_id


@dataclass(frozen=True, slots=True)
class _MessageIndexInfo:
    offset: int
    total_length: int
    chunk_offset: int
    channel_id: int
    entries: tuple[tuple[int, int], ...]


@dataclass(slots=True)
class _ChunkInfo:
    offset: int
    total_length: int
    message_start_time: int
    message_end_time: int
    compression: str
    compressed_size: int
    uncompressed_size: int
    message_offsets: dict[int, dict[int, int]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _ChunkIndexInfo:
    offset: int
    message_start_time: int
    message_end_time: int
    chunk_start_offset: int
    chunk_length: int
    message_index_offsets: dict[int, int]
    message_index_length: int
    compression: str
    compressed_size: int
    uncompressed_size: int


@dataclass(frozen=True, slots=True)
class _AttachmentInfo:
    total_length: int
    log_time: int
    create_time: int
    data_size: int
    name: str
    media_type: str


@dataclass(frozen=True, slots=True)
class _AttachmentIndexInfo:
    offset: int
    target_offset: int
    target_length: int
    log_time: int
    create_time: int
    data_size: int
    name: str
    media_type: str


@dataclass(frozen=True, slots=True)
class _MetadataInfo:
    total_length: int
    name: str


@dataclass(frozen=True, slots=True)
class _MetadataIndexInfo:
    offset: int
    target_offset: int
    target_length: int
    name: str


@dataclass(frozen=True, slots=True)
class _StatisticsInfo:
    offset: int
    message_count: int
    schema_count: int
    channel_count: int
    attachment_count: int
    metadata_count: int
    chunk_count: int
    message_start_time: int
    message_end_time: int
    channel_message_counts: dict[int, int]


@dataclass(slots=True)
class _SummaryGroup:
    opcode: int
    start: int
    length: int


@dataclass(frozen=True, slots=True)
class _SummaryOffsetInfo:
    record_offset: int
    group_opcode: int
    group_start: int
    group_length: int


@dataclass(frozen=True, slots=True)
class _FooterInfo:
    offset: int
    summary_start: int
    summary_offset_start: int
    summary_crc: int
    calculated_summary_crc: int


@dataclass(slots=True)
class _ParseState:
    schemas: dict[int, _Schema] = field(default_factory=dict)
    channels: dict[int, _Channel] = field(default_factory=dict)
    topics: dict[str, _TopicState] = field(default_factory=dict)
    findings: list[VerificationFinding] = field(default_factory=list)
    profile: str = ""
    library: str = ""
    record_count: int = 0
    message_count: int = 0
    header_seen: bool = False
    data_end_seen: bool = False
    footer_seen: bool = False
    data_crc: int = 0
    summary_crc: int = 0
    data_schema_ids: set[int] = field(default_factory=set)
    data_channel_ids: set[int] = field(default_factory=set)
    channel_message_counts: dict[int, int] = field(default_factory=dict)
    message_time_min: int | None = None
    message_time_max: int | None = None
    chunks: dict[int, _ChunkInfo] = field(default_factory=dict)
    chunk_indexes: list[_ChunkIndexInfo] = field(default_factory=list)
    message_indexes: dict[int, _MessageIndexInfo] = field(default_factory=dict)
    attachments: dict[int, _AttachmentInfo] = field(default_factory=dict)
    attachment_indexes: list[_AttachmentIndexInfo] = field(default_factory=list)
    metadata_records: dict[int, _MetadataInfo] = field(default_factory=dict)
    metadata_indexes: list[_MetadataIndexInfo] = field(default_factory=list)
    statistics: list[_StatisticsInfo] = field(default_factory=list)
    summary_groups: list[_SummaryGroup] = field(default_factory=list)
    summary_group_opcodes: set[int] = field(default_factory=set)
    summary_offsets: list[_SummaryOffsetInfo] = field(default_factory=list)
    summary_offset_phase: bool = False
    footer: _FooterInfo | None = None
    current_chunk_offset: int | None = None


class _Cursor:
    def __init__(self, data: bytes | bytearray | memoryview) -> None:
        self.data = memoryview(data)
        self.pos = 0

    def take(self, size: int) -> memoryview:
        if size < 0:
            raise ValueError("negative field size")
        end = self.pos + size
        if end > len(self.data):
            raise ValueError("record payload is truncated")
        value = self.data[self.pos : end]
        self.pos = end
        return value

    def u8(self) -> int:
        return int(struct.unpack("<B", self.take(1))[0])

    def u16(self) -> int:
        return int(struct.unpack("<H", self.take(2))[0])

    def u32(self) -> int:
        return int(struct.unpack("<I", self.take(4))[0])

    def u64(self) -> int:
        return int(struct.unpack("<Q", self.take(8))[0])

    def string(self) -> str:
        return self.take(self.u32()).tobytes().decode("utf-8")

    def byte_array(self) -> bytes:
        return self.take(self.u32()).tobytes()

    def string_map(self) -> dict[str, str]:
        length = self.u32()
        end = self.pos + length
        if end > len(self.data):
            raise ValueError("map payload is truncated")
        result: dict[str, str] = {}
        while self.pos < end:
            key = self.string()
            value = self.string()
            if self.pos > end:
                raise ValueError("map entry exceeds declared map length")
            if key in result:
                raise ValueError(f"map contains duplicate key {key!r}")
            result[key] = value
        if self.pos != end:
            raise ValueError("map length does not end on an entry boundary")
        return result

    def rest(self) -> memoryview:
        return self.take(len(self.data) - self.pos)

    def finish(self) -> None:
        if self.pos != len(self.data):
            raise ValueError(f"record has {len(self.data) - self.pos} trailing bytes")


class _CountingReader:
    def __init__(self, source: ReadableBinaryStream) -> None:
        self._source = source
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        data = self._source.read(size)
        if not isinstance(data, bytes):
            raise TypeError("object storage reader must return bytes")
        self.count += len(data)
        return data

    def close(self) -> None:
        self._source.close()
