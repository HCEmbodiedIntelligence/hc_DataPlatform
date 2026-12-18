"""Bounded-memory MCAP integrity verification and deterministic inventory."""

from __future__ import annotations

import struct
import zlib
from contextlib import closing
from typing import Any

from .internal.mcap_records import (
    _INDEX_RECORDS,
    _KNOWN_COMPRESSIONS,
    _SUMMARY_RECORDS,
    ATTACHMENT,
    ATTACHMENT_INDEX,
    CHANNEL,
    CHUNK,
    CHUNK_INDEX,
    DATA_END,
    FOOTER,
    HEADER,
    MCAP_MAGIC,
    MESSAGE,
    MESSAGE_INDEX,
    METADATA,
    METADATA_INDEX,
    SCHEMA,
    STATISTICS,
    SUMMARY_OFFSET,
    _Channel,
    _ChunkIndexInfo,
    _ChunkInfo,
    _CountingReader,
    _Cursor,
    _FooterInfo,
    _MalformedMcap,
    _MessageIndexInfo,
    _ParseState,
    _Schema,
    _TopicState,
)
from .internal.summary_validation import _McapSummaryValidationMixin
from .models import (
    RawVerificationReportV1,
    VerificationCode,
    VerificationSeverity,
    VerificationStatus,
)
from .ports import ChunkDecompressor, DecoderProbe, ReadableBinaryStream, ReadableObjectStorage

__all__ = ["MCAP_MAGIC", "McapSdkChunkDecompressor", "McapVerifier"]


class McapSdkChunkDecompressor:
    """Use the official MCAP SDK only for registered chunk compression codecs.

    Container framing and index validation intentionally remain in ``McapVerifier``.
    Imports are lazy so uncompressed MCAP verification does not require the data extra.
    """

    def decompress(
        self,
        *,
        compression: str,
        data: bytes,
        uncompressed_size: int,
    ) -> bytes:
        try:
            from mcap.records import Chunk
            from mcap.stream_reader import get_chunk_data_stream
        except ImportError as exc:  # pragma: no cover - exercised without the data extra
            raise RuntimeError("install the 'data' extra to read compressed MCAP chunks") from exc

        chunk: Any = Chunk(
            compression=compression,
            data=data,
            message_end_time=0,
            message_start_time=0,
            uncompressed_crc=0,
            uncompressed_size=uncompressed_size,
        )
        stream, decoded_size = get_chunk_data_stream(chunk, validate_crc=False)
        return bytes(stream.read(decoded_size))



class McapVerifier(_McapSummaryValidationMixin):
    """Stream an MCAP byte source once and emit a deterministic structural report."""

    def __init__(
        self,
        storage: ReadableObjectStorage,
        decoder: DecoderProbe | None = None,
        *,
        chunk_decompressor: ChunkDecompressor | None = None,
        max_record_size: int = 128 * 1024 * 1024,
        max_chunk_size: int = 256 * 1024 * 1024,
        read_block_size: int = 1024 * 1024,
    ) -> None:
        if max_record_size < 1 or max_chunk_size < 1 or read_block_size < 1:
            raise ValueError("verification size limits must be positive")
        self._storage = storage
        self._decoder = decoder
        self._chunk_decompressor = chunk_decompressor or McapSdkChunkDecompressor()
        self._max_record_size = max_record_size
        self._max_chunk_size = max_chunk_size
        self._read_block_size = read_block_size


    def verify(
        self,
        *,
        rollout_id: str,
        object_key: str,
        source_sha256: str,
        required_topics: set[str],
        known_optional_topics: set[str] | None = None,
    ) -> RawVerificationReportV1:
        return self.verify_stream(
            rollout_id=rollout_id,
            object_key=object_key,
            source_sha256=source_sha256,
            required_topics=required_topics,
            known_optional_topics=known_optional_topics,
            stream=self._storage.open_reader(object_key),
        )


    def verify_stream(
        self,
        *,
        rollout_id: str,
        object_key: str,
        source_sha256: str,
        required_topics: set[str],
        known_optional_topics: set[str] | None = None,
        stream: ReadableBinaryStream,
    ) -> RawVerificationReportV1:
        """Verify an already-open stream without performing another object-store GET."""

        state = _ParseState()
        with closing(_CountingReader(stream)) as counted:
            try:
                self._parse_stream(counted, state)
            except _MalformedMcap as exc:
                self._add_finding(state, exc.code, str(exc), offset=exc.offset)
                self._drain(counted)
            object_size = counted.count

        self._finalize_findings(state, required_topics, known_optional_topics or set())
        findings = tuple(sorted(state.findings, key=self._finding_key))
        status = (
            VerificationStatus.REJECTED
            if any(item.severity == VerificationSeverity.ERROR for item in findings)
            else VerificationStatus.VERIFIED
        )
        return RawVerificationReportV1.build(
            rollout_id=rollout_id,
            object_key=object_key,
            source_sha256=source_sha256,
            object_size=object_size,
            profile=state.profile,
            library=state.library,
            record_count=state.record_count,
            message_count=state.message_count,
            schemas=len(state.schemas),
            channels=len(state.channels),
            chunks=len(state.chunks),
            schema_inventory=tuple(self._schema_inventory(state)),
            channel_inventory=tuple(self._channel_inventory(state)),
            topics=tuple(self._topic_inventory(state)),
            findings=findings,
            status=status,
        )


    def _parse_stream(self, stream: _CountingReader, state: _ParseState) -> None:
        magic = self._read_exact(stream, len(MCAP_MAGIC), 0, VerificationCode.MISSING_MAGIC)
        if magic != MCAP_MAGIC:
            raise _MalformedMcap(VerificationCode.MISSING_MAGIC, "leading MCAP magic is missing", 0)
        state.data_crc = zlib.crc32(magic)

        while True:
            record_offset = stream.count
            opcode_raw = stream.read(1)
            if not opcode_raw:
                code = (
                    VerificationCode.FOOTER_MISSING
                    if state.data_end_seen
                    else VerificationCode.TRUNCATED
                )
                message = (
                    "footer record is missing"
                    if state.data_end_seen
                    else "unexpected EOF before DataEnd"
                )
                raise _MalformedMcap(code, message, record_offset)
            opcode = opcode_raw[0]
            length_raw = self._read_exact(stream, 8, stream.count, VerificationCode.TRUNCATED)
            length = struct.unpack("<Q", length_raw)[0]
            if length > self._max_record_size:
                raise _MalformedMcap(
                    VerificationCode.RECORD_TOO_LARGE,
                    f"record length {length} exceeds configured limit {self._max_record_size}",
                    record_offset,
                )
            payload = self._read_exact(stream, length, stream.count, VerificationCode.TRUNCATED)
            total_length = 9 + length
            state.record_count += 1

            if not state.data_end_seen:
                if opcode != DATA_END:
                    state.data_crc = zlib.crc32(opcode_raw, state.data_crc)
                    state.data_crc = zlib.crc32(length_raw, state.data_crc)
                    state.data_crc = zlib.crc32(payload, state.data_crc)
            elif opcode != FOOTER:
                state.summary_crc = zlib.crc32(opcode_raw, state.summary_crc)
                state.summary_crc = zlib.crc32(length_raw, state.summary_crc)
                state.summary_crc = zlib.crc32(payload, state.summary_crc)

            try:
                self._consume_outer_record(opcode, payload, record_offset, total_length, state)
            except (UnicodeDecodeError, ValueError, struct.error) as exc:
                if opcode in _INDEX_RECORDS:
                    code = VerificationCode.INDEX_INVALID
                elif state.data_end_seen and opcode != FOOTER:
                    code = VerificationCode.SUMMARY_INVALID
                else:
                    code = VerificationCode.RECORD_INVALID
                raise _MalformedMcap(code, str(exc), record_offset) from exc

            if opcode == FOOTER:
                trailing = self._read_exact(
                    stream,
                    len(MCAP_MAGIC),
                    stream.count,
                    VerificationCode.TRAILING_MAGIC_MISSING,
                )
                if trailing != MCAP_MAGIC:
                    raise _MalformedMcap(
                        VerificationCode.TRAILING_MAGIC_MISSING,
                        "footer is not followed by the final MCAP magic",
                        stream.count - len(MCAP_MAGIC),
                    )
                if stream.read(1):
                    raise _MalformedMcap(
                        VerificationCode.TRAILING_MAGIC_MISSING,
                        "trailing bytes follow the final MCAP magic",
                        stream.count - 1,
                    )
                return


    def _consume_outer_record(
        self,
        opcode: int,
        payload: bytearray,
        offset: int,
        total_length: int,
        state: _ParseState,
    ) -> None:
        if state.record_count == 1 and opcode != HEADER:
            raise _MalformedMcap(
                VerificationCode.HEADER_MISSING,
                "Header must be the first record after leading magic",
                offset,
            )
        if opcode == HEADER:
            if state.header_seen or state.record_count != 1:
                raise ValueError("Header must occur exactly once as the first record")
            cursor = _Cursor(payload)
            state.profile = cursor.string()
            state.library = cursor.string()
            cursor.finish()
            state.header_seen = True
            return
        if opcode == FOOTER:
            self._consume_footer(payload, offset, state)
            return
        if not state.data_end_seen:
            self._consume_data_record(opcode, payload, offset, total_length, state)
            return

        if opcode == SUMMARY_OFFSET:
            state.summary_offset_phase = True
            self._consume_summary_offset(payload, offset, state)
            return
        if state.summary_offset_phase:
            raise ValueError("summary record occurs after the Summary Offset section began")
        if opcode in _SUMMARY_RECORDS or opcode >= 0x80:
            self._track_summary_group(opcode, offset, total_length, state)
            self._consume_summary_record(opcode, payload, offset, state)
            return
        raise ValueError(f"opcode 0x{opcode:02x} is not allowed after DataEnd")


    def _consume_data_record(
        self,
        opcode: int,
        payload: bytearray,
        offset: int,
        total_length: int,
        state: _ParseState,
    ) -> None:
        if opcode == SCHEMA:
            state.current_chunk_offset = None
            self._consume_schema(payload, state, in_data=True)
        elif opcode == CHANNEL:
            state.current_chunk_offset = None
            self._consume_channel(payload, state, in_data=True)
        elif opcode == MESSAGE:
            state.current_chunk_offset = None
            self._consume_message(payload, state)
        elif opcode == CHUNK:
            self._consume_chunk(payload, offset, total_length, state)
            state.current_chunk_offset = offset
        elif opcode == MESSAGE_INDEX:
            if state.current_chunk_offset is None:
                raise ValueError("Message Index does not immediately follow a Chunk")
            self._consume_message_index(
                payload,
                offset,
                total_length,
                state.current_chunk_offset,
                state,
            )
        elif opcode == ATTACHMENT:
            state.current_chunk_offset = None
            self._consume_attachment(payload, offset, total_length, state)
        elif opcode == METADATA:
            state.current_chunk_offset = None
            self._consume_metadata(payload, offset, total_length, state)
        elif opcode == DATA_END:
            state.current_chunk_offset = None
            cursor = _Cursor(payload)
            expected_crc = cursor.u32()
            cursor.finish()
            if expected_crc and expected_crc != state.data_crc:
                self._add_finding(
                    state,
                    VerificationCode.DATA_SECTION_CRC_MISMATCH,
                    "data section CRC32 does not match",
                    offset=offset,
                )
            state.data_end_seen = True
        elif opcode in _SUMMARY_RECORDS or opcode == SUMMARY_OFFSET:
            raise ValueError("summary or index record occurs before DataEnd")
        elif opcode < 0x80:
            state.current_chunk_offset = None
            # Unknown standard opcodes are skipped for binary forward compatibility.
            return
        else:
            state.current_chunk_offset = None


    def _consume_summary_record(
        self, opcode: int, payload: bytearray, offset: int, state: _ParseState
    ) -> None:
        if opcode == SCHEMA:
            self._consume_schema(payload, state, in_data=False)
        elif opcode == CHANNEL:
            self._consume_channel(payload, state, in_data=False)
        elif opcode == CHUNK_INDEX:
            self._consume_chunk_index(payload, offset, state)
        elif opcode == ATTACHMENT_INDEX:
            self._consume_attachment_index(payload, offset, state)
        elif opcode == METADATA_INDEX:
            self._consume_metadata_index(payload, offset, state)
        elif opcode == STATISTICS:
            self._consume_statistics(payload, offset, state)


    def _consume_schema(
        self, payload: bytearray | memoryview, state: _ParseState, *, in_data: bool
    ) -> None:
        cursor = _Cursor(payload)
        schema_id = cursor.u16()
        if schema_id == 0:
            raise ValueError("Schema id 0 is reserved")
        schema = _Schema(schema_id, cursor.string(), cursor.string(), cursor.byte_array())
        cursor.finish()
        existing = state.schemas.get(schema_id)
        if existing is not None and existing != schema:
            raise ValueError(f"Schema id {schema_id} has conflicting definitions")
        state.schemas[schema_id] = schema
        if in_data:
            state.data_schema_ids.add(schema_id)


    def _consume_channel(
        self, payload: bytearray | memoryview, state: _ParseState, *, in_data: bool
    ) -> None:
        cursor = _Cursor(payload)
        channel_id = cursor.u16()
        schema_id = cursor.u16()
        topic = cursor.string()
        message_encoding = cursor.string()
        cursor.string_map()
        cursor.finish()
        channel = _Channel(channel_id, schema_id, topic, message_encoding)
        existing = state.channels.get(channel_id)
        if existing is not None and existing != channel:
            raise ValueError(f"Channel id {channel_id} has conflicting definitions")
        state.channels[channel_id] = channel
        topic_state = state.topics.setdefault(topic, _TopicState())
        topic_state.channel_ids.add(channel_id)
        if in_data:
            state.data_channel_ids.add(channel_id)


    def _consume_message(
        self, payload: bytearray | memoryview, state: _ParseState
    ) -> tuple[int, int]:
        cursor = _Cursor(payload)
        channel_id = cursor.u16()
        cursor.u32()  # sequence
        log_time = cursor.u64()
        cursor.u64()  # publish time
        data = cursor.rest()
        channel = state.channels.get(channel_id)
        if channel is None or channel_id not in state.data_channel_ids:
            raise ValueError(f"Message references Channel {channel_id} before its data definition")
        topic = state.topics[channel.topic]
        topic.observe(channel_id, log_time, data)
        state.message_count += 1
        state.channel_message_counts[channel_id] = (
            state.channel_message_counts.get(channel_id, 0) + 1
        )
        state.message_time_min = (
            log_time if state.message_time_min is None else min(state.message_time_min, log_time)
        )
        state.message_time_max = (
            log_time if state.message_time_max is None else max(state.message_time_max, log_time)
        )
        return channel_id, log_time


    def _consume_chunk(
        self,
        payload: bytearray,
        offset: int,
        total_length: int,
        state: _ParseState,
    ) -> None:
        cursor = _Cursor(payload)
        message_start_time = cursor.u64()
        message_end_time = cursor.u64()
        uncompressed_size = cursor.u64()
        expected_crc = cursor.u32()
        compression = cursor.string()
        compressed_size = cursor.u64()
        records = cursor.take(compressed_size)
        cursor.finish()
        chunk = _ChunkInfo(
            offset=offset,
            total_length=total_length,
            message_start_time=message_start_time,
            message_end_time=message_end_time,
            compression=compression,
            compressed_size=compressed_size,
            uncompressed_size=uncompressed_size,
        )
        if offset in state.chunks:
            raise ValueError(f"duplicate Chunk offset {offset}")
        state.chunks[offset] = chunk

        if uncompressed_size > self._max_chunk_size:
            self._add_finding(
                state,
                VerificationCode.CHUNK_TOO_LARGE,
                f"chunk expands to {uncompressed_size} bytes, above {self._max_chunk_size}",
                offset=offset,
            )
            return
        if not compression:
            decoded: bytes | memoryview = records
        elif compression not in _KNOWN_COMPRESSIONS:
            self._add_finding(
                state,
                VerificationCode.UNSUPPORTED_COMPRESSION,
                f"unsupported chunk compression {compression!r}",
                offset=offset,
            )
            return
        else:
            try:
                decoded = self._chunk_decompressor.decompress(
                    compression=compression,
                    data=records.tobytes(),
                    uncompressed_size=uncompressed_size,
                )
            except RuntimeError as exc:
                self._add_finding(
                    state,
                    VerificationCode.UNSUPPORTED_COMPRESSION,
                    str(exc),
                    offset=offset,
                )
                return
            except Exception as exc:  # codec libraries use implementation-specific errors
                self._add_finding(
                    state,
                    VerificationCode.CHUNK_DECOMPRESSION_FAILED,
                    f"failed to decompress {compression!r} chunk: {exc}",
                    offset=offset,
                )
                return

        if len(decoded) != uncompressed_size:
            message = (
                f"chunk declares {uncompressed_size} uncompressed bytes but produced {len(decoded)}"
            )
            self._add_finding(
                state,
                VerificationCode.CHUNK_SIZE_MISMATCH,
                message,
                offset=offset,
            )
            return
        if expected_crc and (zlib.crc32(decoded) & 0xFFFFFFFF) != expected_crc:
            self._add_finding(
                state,
                VerificationCode.CHUNK_CRC_MISMATCH,
                "uncompressed chunk CRC32 does not match",
                offset=offset,
            )
            return
        self._consume_chunk_records(memoryview(decoded), chunk, state)


    def _consume_chunk_records(
        self, records: memoryview, chunk: _ChunkInfo, state: _ParseState
    ) -> None:
        cursor = _Cursor(records)
        observed_min: int | None = None
        observed_max: int | None = None
        while cursor.pos < len(cursor.data):
            nested_offset = cursor.pos
            opcode = cursor.u8()
            length = cursor.u64()
            if length > self._max_record_size:
                raise ValueError(f"nested record length {length} exceeds configured limit")
            payload = cursor.take(length)
            state.record_count += 1
            if opcode == SCHEMA:
                self._consume_schema(payload, state, in_data=True)
            elif opcode == CHANNEL:
                self._consume_channel(payload, state, in_data=True)
            elif opcode == MESSAGE:
                channel_id, log_time = self._consume_message(payload, state)
                offsets = chunk.message_offsets.setdefault(channel_id, {})
                offsets[nested_offset] = log_time
                observed_min = log_time if observed_min is None else min(observed_min, log_time)
                observed_max = log_time if observed_max is None else max(observed_max, log_time)
            elif opcode < 0x80:
                # Future chunk-contained records are length-delimited and safe to skip.
                continue
        if observed_min is None:
            if chunk.message_start_time or chunk.message_end_time:
                raise ValueError("empty Chunk must declare a zero message time range")
        elif (chunk.message_start_time, chunk.message_end_time) != (observed_min, observed_max):
            raise ValueError("Chunk message time range does not match traversed messages")


    def _consume_message_index(
        self,
        payload: bytearray,
        offset: int,
        total_length: int,
        chunk_offset: int,
        state: _ParseState,
    ) -> None:
        cursor = _Cursor(payload)
        channel_id = cursor.u16()
        records_length = cursor.u32()
        if records_length % 16:
            raise ValueError("Message Index entries length must be divisible by 16")
        end = cursor.pos + records_length
        entries: list[tuple[int, int]] = []
        while cursor.pos < end:
            entries.append((cursor.u64(), cursor.u64()))
        cursor.finish()
        if offset in state.message_indexes:
            raise ValueError(f"duplicate Message Index offset {offset}")
        state.message_indexes[offset] = _MessageIndexInfo(
            offset=offset,
            total_length=total_length,
            chunk_offset=chunk_offset,
            channel_id=channel_id,
            entries=tuple(entries),
        )


    def _consume_chunk_index(self, payload: bytearray, offset: int, state: _ParseState) -> None:
        cursor = _Cursor(payload)
        message_start_time = cursor.u64()
        message_end_time = cursor.u64()
        chunk_start_offset = cursor.u64()
        chunk_length = cursor.u64()
        offsets_length = cursor.u32()
        if offsets_length % 10:
            raise ValueError("Chunk Index message offsets length must be divisible by 10")
        offsets_end = cursor.pos + offsets_length
        message_index_offsets: dict[int, int] = {}
        while cursor.pos < offsets_end:
            channel_id = cursor.u16()
            if channel_id in message_index_offsets:
                raise ValueError(f"Chunk Index repeats Channel {channel_id}")
            message_index_offsets[channel_id] = cursor.u64()
        message_index_length = cursor.u64()
        compression = cursor.string()
        compressed_size = cursor.u64()
        uncompressed_size = cursor.u64()
        cursor.finish()
        state.chunk_indexes.append(
            _ChunkIndexInfo(
                offset=offset,
                message_start_time=message_start_time,
                message_end_time=message_end_time,
                chunk_start_offset=chunk_start_offset,
                chunk_length=chunk_length,
                message_index_offsets=message_index_offsets,
                message_index_length=message_index_length,
                compression=compression,
                compressed_size=compressed_size,
                uncompressed_size=uncompressed_size,
            )
        )


    def _consume_footer(self, payload: bytearray, offset: int, state: _ParseState) -> None:
        if state.footer_seen:
            raise ValueError("Footer occurs more than once")
        cursor = _Cursor(payload)
        summary_start = cursor.u64()
        summary_offset_start = cursor.u64()
        summary_crc = cursor.u32()
        cursor.finish()
        prefix = struct.pack("<BQQQ", FOOTER, 20, summary_start, summary_offset_start)
        calculated = zlib.crc32(prefix, state.summary_crc)
        state.footer = _FooterInfo(
            offset=offset,
            summary_start=summary_start,
            summary_offset_start=summary_offset_start,
            summary_crc=summary_crc,
            calculated_summary_crc=calculated,
        )
        state.footer_seen = True


    def _read_exact(
        self,
        stream: _CountingReader,
        size: int,
        offset: int,
        code: VerificationCode,
    ) -> bytearray:
        result = bytearray()
        while len(result) < size:
            chunk = stream.read(min(size - len(result), self._read_block_size))
            if not chunk:
                raise _MalformedMcap(code, f"expected {size} bytes", offset)
            result.extend(chunk)
        return result


    def _drain(self, stream: _CountingReader) -> None:
        while stream.read(self._read_block_size):
            pass

