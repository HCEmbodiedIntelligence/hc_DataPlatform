"""Summary, index, statistics, and inventory validation helpers for McapVerifier."""

from __future__ import annotations

import hashlib
import zlib

from ..models import (
    ChannelInventoryV1,
    SchemaInventoryV1,
    TopicInventoryV1,
    VerificationCode,
    VerificationFinding,
    VerificationSeverity,
)
from .mcap_records import (
    _AttachmentIndexInfo,
    _AttachmentInfo,
    _ChunkIndexInfo,
    _ChunkInfo,
    _Cursor,
    _MessageIndexInfo,
    _MetadataIndexInfo,
    _MetadataInfo,
    _ParseState,
    _StatisticsInfo,
    _SummaryGroup,
    _SummaryOffsetInfo,
)


class _McapSummaryValidationMixin:
    def _finalize_findings(
        self,
        state: _ParseState,
        required_topics: set[str],
        known_optional_topics: set[str],
    ) -> None:
        if not state.header_seen and not self._has_code(state, VerificationCode.HEADER_MISSING):
            self._add_finding(state, VerificationCode.HEADER_MISSING, "Header record is missing")
        if not state.data_end_seen and not self._has_code(state, VerificationCode.DATA_END_MISSING):
            self._add_finding(state, VerificationCode.DATA_END_MISSING, "DataEnd record is missing")
        if not state.footer_seen and not self._has_code(state, VerificationCode.FOOTER_MISSING):
            self._add_finding(state, VerificationCode.FOOTER_MISSING, "Footer record is missing")
        if state.footer_seen:
            self._validate_summary(state)
            self._validate_indexes(state)
            self._validate_statistics(state)

        for topic in sorted(required_topics - state.topics.keys()):
            self._add_finding(
                state,
                VerificationCode.REQUIRED_TOPIC_MISSING,
                "required topic is absent",
                topic=topic,
            )
        for topic in sorted(state.topics):
            item = state.topics[topic]
            if topic not in required_topics and topic not in known_optional_topics:
                self._add_finding(
                    state,
                    VerificationCode.UNKNOWN_OPTIONAL_TOPIC,
                    "unknown optional topic retained in inventory",
                    severity=VerificationSeverity.WARNING,
                    topic=topic,
                )
            if item.message_count == 0 or item.sample_channel_id is None or item.sample is None:
                self._add_finding(
                    state,
                    VerificationCode.TOPIC_EMPTY,
                    "topic has no message to decode",
                    topic=topic,
                )
                continue
            channel = state.channels[item.sample_channel_id]
            schema = state.schemas.get(channel.schema_id)
            if schema is None:
                self._add_finding(
                    state,
                    VerificationCode.SCHEMA_MISSING,
                    "channel schema is absent",
                    topic=topic,
                )
                continue
            if self._decoder is None:
                self._add_finding(
                    state,
                    VerificationCode.DECODE_FAILED,
                    "decoder probe is not configured",
                    topic=topic,
                )
                continue
            item.decode_checked = True
            if not self._decoder.supports(channel.message_encoding, schema.encoding):
                item.decodable = False
                self._add_finding(
                    state,
                    VerificationCode.DECODE_FAILED,
                    "no decoder supports the schema pair",
                    topic=topic,
                )
                continue
            try:
                self._decoder.probe(
                    message_encoding=channel.message_encoding,
                    schema_encoding=schema.encoding,
                    schema_name=schema.name,
                    schema_data=schema.data,
                    message_data=item.sample,
                )
            except (TypeError, ValueError) as exc:
                item.decodable = False
                self._add_finding(state, VerificationCode.DECODE_FAILED, str(exc), topic=topic)
            else:
                item.decodable = True


    def _validate_summary(self, state: _ParseState) -> None:
        footer = state.footer
        if footer is None:
            return
        expected_summary_start = state.summary_groups[0].start if state.summary_groups else 0
        expected_offset_start = (
            state.summary_offsets[0].record_offset if state.summary_offsets else 0
        )
        if footer.summary_start != expected_summary_start:
            message = (
                f"Footer summary_start {footer.summary_start} "
                f"does not match {expected_summary_start}"
            )
            self._add_finding(
                state,
                VerificationCode.SUMMARY_INVALID,
                message,
                offset=footer.offset,
            )
        if footer.summary_offset_start != expected_offset_start:
            self._add_finding(
                state,
                VerificationCode.SUMMARY_INVALID,
                "Footer summary_offset_start does not match the Summary Offset section",
                offset=footer.offset,
            )
        if state.summary_offsets:
            entries: dict[int, _SummaryOffsetInfo] = {}
            for offset_entry in state.summary_offsets:
                if offset_entry.group_opcode in entries:
                    self._add_finding(
                        state,
                        VerificationCode.INDEX_INVALID,
                        f"duplicate Summary Offset for opcode 0x{offset_entry.group_opcode:02x}",
                        offset=offset_entry.record_offset,
                    )
                entries[offset_entry.group_opcode] = offset_entry
            for group in state.summary_groups:
                group_entry = entries.get(group.opcode)
                if group_entry is None or (group_entry.group_start, group_entry.group_length) != (
                    group.start,
                    group.length,
                ):
                    self._add_finding(
                        state,
                        VerificationCode.INDEX_INVALID,
                        f"Summary Offset does not describe opcode 0x{group.opcode:02x} group",
                        offset=footer.offset,
                    )
            actual_opcodes = {group.opcode for group in state.summary_groups}
            for opcode, offset_entry in entries.items():
                if opcode not in actual_opcodes and offset_entry.group_length != 0:
                    self._add_finding(
                        state,
                        VerificationCode.INDEX_INVALID,
                        f"Summary Offset targets absent opcode 0x{opcode:02x}",
                        offset=offset_entry.record_offset,
                    )
        if footer.summary_crc and footer.summary_crc != footer.calculated_summary_crc:
            self._add_finding(
                state,
                VerificationCode.SUMMARY_CRC_MISMATCH,
                "summary section CRC32 does not match",
                offset=footer.offset,
            )


    def _validate_indexes(self, state: _ParseState) -> None:
        for message_index in state.message_indexes.values():
            message_chunk = state.chunks[message_index.chunk_offset]
            self._validate_message_index_entries(message_index, message_chunk, state)

        referenced_chunks: set[int] = set()
        for chunk_index in state.chunk_indexes:
            chunk = state.chunks.get(chunk_index.chunk_start_offset)
            if chunk is None:
                self._add_finding(
                    state,
                    VerificationCode.INDEX_INVALID,
                    f"Chunk Index references missing Chunk at {chunk_index.chunk_start_offset}",
                    offset=chunk_index.offset,
                )
                continue
            if chunk.offset in referenced_chunks:
                self._add_finding(
                    state,
                    VerificationCode.INDEX_INVALID,
                    f"multiple Chunk Index records reference Chunk at {chunk.offset}",
                    offset=chunk_index.offset,
                )
            referenced_chunks.add(chunk.offset)
            expected = (
                chunk.message_start_time,
                chunk.message_end_time,
                chunk.total_length,
                chunk.compression,
                chunk.compressed_size,
                chunk.uncompressed_size,
            )
            observed = (
                chunk_index.message_start_time,
                chunk_index.message_end_time,
                chunk_index.chunk_length,
                chunk_index.compression,
                chunk_index.compressed_size,
                chunk_index.uncompressed_size,
            )
            if observed != expected:
                self._add_finding(
                    state,
                    VerificationCode.INDEX_INVALID,
                    f"Chunk Index fields do not match Chunk at {chunk.offset}",
                    offset=chunk_index.offset,
                )
            self._validate_message_indexes(chunk_index, chunk, state)
        if state.chunk_indexes and referenced_chunks != set(state.chunks):
            self._add_finding(
                state,
                VerificationCode.INDEX_INVALID,
                "Chunk Index summary does not cover every Chunk",
            )

        for attachment_index in state.attachment_indexes:
            attachment = state.attachments.get(attachment_index.target_offset)
            expected_attachment: tuple[int, int, int, int, str, str] | None = None
            if attachment is not None:
                expected_attachment = (
                    attachment.total_length,
                    attachment.log_time,
                    attachment.create_time,
                    attachment.data_size,
                    attachment.name,
                    attachment.media_type,
                )
            observed_attachment = (
                attachment_index.target_length,
                attachment_index.log_time,
                attachment_index.create_time,
                attachment_index.data_size,
                attachment_index.name,
                attachment_index.media_type,
            )
            if expected_attachment != observed_attachment:
                message = (
                    "Attachment Index references invalid record at "
                    f"{attachment_index.target_offset}"
                )
                self._add_finding(
                    state,
                    VerificationCode.INDEX_INVALID,
                    message,
                    offset=attachment_index.offset,
                )
        for metadata_index in state.metadata_indexes:
            metadata = state.metadata_records.get(metadata_index.target_offset)
            if metadata is None or (metadata_index.target_length, metadata_index.name) != (
                metadata.total_length,
                metadata.name,
            ):
                self._add_finding(
                    state,
                    VerificationCode.INDEX_INVALID,
                    f"Metadata Index references invalid record at {metadata_index.target_offset}",
                    offset=metadata_index.offset,
                )


    def _validate_message_indexes(
        self, index: _ChunkIndexInfo, chunk: _ChunkInfo, state: _ParseState
    ) -> None:
        message_indexes: list[_MessageIndexInfo] = []
        for channel_id, index_offset in sorted(index.message_index_offsets.items()):
            message_index = state.message_indexes.get(index_offset)
            if message_index is None or message_index.channel_id != channel_id:
                self._add_finding(
                    state,
                    VerificationCode.INDEX_INVALID,
                    f"Chunk Index references invalid Message Index at {index_offset}",
                    offset=index.offset,
                )
                continue
            message_indexes.append(message_index)
        message_indexes.sort(key=lambda item: item.offset)
        if message_indexes:
            expected_offset = chunk.offset + chunk.total_length
            for message_index in message_indexes:
                if message_index.offset != expected_offset:
                    self._add_finding(
                        state,
                        VerificationCode.INDEX_INVALID,
                        "Message Index records are not contiguous after their Chunk",
                        offset=index.offset,
                    )
                    break
                expected_offset += message_index.total_length
            actual_length = sum(item.total_length for item in message_indexes)
        else:
            actual_length = 0
        if index.message_index_length != actual_length:
            self._add_finding(
                state,
                VerificationCode.INDEX_INVALID,
                "Chunk Index message_index_length does not match referenced records",
                offset=index.offset,
            )


    def _validate_message_index_entries(
        self,
        message_index: _MessageIndexInfo,
        chunk: _ChunkInfo,
        state: _ParseState,
    ) -> None:
        expected_offsets = chunk.message_offsets.get(message_index.channel_id, {})
        for log_time, message_offset in message_index.entries:
            if expected_offsets.get(message_offset) != log_time:
                message = (
                    "Message Index entry does not reference a traversed "
                    f"Channel {message_index.channel_id} message"
                )
                self._add_finding(
                    state,
                    VerificationCode.INDEX_INVALID,
                    message,
                    offset=message_index.offset,
                )
                break


    def _validate_statistics(self, state: _ParseState) -> None:
        if len(state.statistics) > 1:
            self._add_finding(
                state,
                VerificationCode.SUMMARY_INVALID,
                "Summary contains more than one Statistics record",
            )
        if not state.statistics:
            return
        info = state.statistics[0]
        expected = (
            state.message_count,
            len(state.data_schema_ids),
            len(state.data_channel_ids),
            len(state.attachments),
            len(state.metadata_records),
            len(state.chunks),
            state.message_time_min or 0,
            state.message_time_max or 0,
        )
        observed = (
            info.message_count,
            info.schema_count,
            info.channel_count,
            info.attachment_count,
            info.metadata_count,
            info.chunk_count,
            info.message_start_time,
            info.message_end_time,
        )
        if observed != expected or (
            info.channel_message_counts
            and info.channel_message_counts != state.channel_message_counts
        ):
            self._add_finding(
                state,
                VerificationCode.SUMMARY_INVALID,
                "Statistics record does not match traversed data",
                offset=info.offset,
            )


    @staticmethod
    def _schema_inventory(state: _ParseState) -> list[SchemaInventoryV1]:
        return [
            SchemaInventoryV1(
                schema_id=schema.schema_id,
                name=schema.name,
                encoding=schema.encoding,
                data_size=len(schema.data),
                data_sha256=hashlib.sha256(schema.data).hexdigest(),
            )
            for _, schema in sorted(state.schemas.items())
        ]


    @staticmethod
    def _channel_inventory(state: _ParseState) -> list[ChannelInventoryV1]:
        return [
            ChannelInventoryV1(
                channel_id=channel.channel_id,
                schema_id=channel.schema_id,
                topic=channel.topic,
                message_encoding=channel.message_encoding,
            )
            for _, channel in sorted(state.channels.items())
        ]


    @staticmethod
    def _topic_inventory(state: _ParseState) -> list[TopicInventoryV1]:
        result: list[TopicInventoryV1] = []
        for topic, item in sorted(state.topics.items()):
            channel_id = item.sample_channel_id or min(item.channel_ids)
            channel = state.channels[channel_id]
            schema = state.schemas.get(channel.schema_id)
            result.append(
                TopicInventoryV1(
                    topic=topic,
                    channel_ids=tuple(sorted(item.channel_ids)),
                    message_encoding=channel.message_encoding,
                    schema_name=schema.name if schema else None,
                    schema_encoding=schema.encoding if schema else None,
                    message_count=item.message_count,
                    log_time_min_ns=item.log_time_min_ns,
                    log_time_max_ns=item.log_time_max_ns,
                    decode_checked=item.decode_checked,
                    decodable=item.decodable,
                )
            )
        return result


    @staticmethod
    def _add_finding(
        state: _ParseState,
        code: VerificationCode,
        message: str,
        *,
        severity: VerificationSeverity = VerificationSeverity.ERROR,
        topic: str | None = None,
        offset: int | None = None,
    ) -> None:
        finding = VerificationFinding(
            code=code,
            severity=severity,
            message=message,
            topic=topic,
            record_offset=offset,
        )
        if finding not in state.findings:
            state.findings.append(finding)


    @staticmethod
    def _has_code(state: _ParseState, code: VerificationCode) -> bool:
        return any(finding.code == code for finding in state.findings)


    @staticmethod
    def _finding_key(item: VerificationFinding) -> tuple[str, str, int, str]:
        offset = item.record_offset if item.record_offset is not None else -1
        return (item.code.value, item.topic or "", offset, item.message)

    def _consume_attachment(
        self,
        payload: bytearray,
        offset: int,
        total_length: int,
        state: _ParseState,
    ) -> None:
        cursor = _Cursor(payload)
        log_time = cursor.u64()
        create_time = cursor.u64()
        name = cursor.string()
        media_type = cursor.string()
        data_size = cursor.u64()
        cursor.take(data_size)
        expected_crc = cursor.u32()
        cursor.finish()
        if expected_crc and zlib.crc32(memoryview(payload)[:-4]) != expected_crc:
            raise ValueError("Attachment CRC32 does not match")
        state.attachments[offset] = _AttachmentInfo(
            total_length, log_time, create_time, data_size, name, media_type
        )


    def _consume_attachment_index(
        self, payload: bytearray, offset: int, state: _ParseState
    ) -> None:
        cursor = _Cursor(payload)
        info = _AttachmentIndexInfo(
            offset=offset,
            target_offset=cursor.u64(),
            target_length=cursor.u64(),
            log_time=cursor.u64(),
            create_time=cursor.u64(),
            data_size=cursor.u64(),
            name=cursor.string(),
            media_type=cursor.string(),
        )
        cursor.finish()
        state.attachment_indexes.append(info)


    def _consume_metadata(
        self,
        payload: bytearray,
        offset: int,
        total_length: int,
        state: _ParseState,
    ) -> None:
        cursor = _Cursor(payload)
        name = cursor.string()
        cursor.string_map()
        cursor.finish()
        state.metadata_records[offset] = _MetadataInfo(total_length=total_length, name=name)


    def _consume_metadata_index(self, payload: bytearray, offset: int, state: _ParseState) -> None:
        cursor = _Cursor(payload)
        info = _MetadataIndexInfo(
            offset=offset,
            target_offset=cursor.u64(),
            target_length=cursor.u64(),
            name=cursor.string(),
        )
        cursor.finish()
        state.metadata_indexes.append(info)


    def _consume_statistics(self, payload: bytearray, offset: int, state: _ParseState) -> None:
        cursor = _Cursor(payload)
        message_count = cursor.u64()
        schema_count = cursor.u16()
        channel_count = cursor.u32()
        attachment_count = cursor.u32()
        metadata_count = cursor.u32()
        chunk_count = cursor.u32()
        message_start_time = cursor.u64()
        message_end_time = cursor.u64()
        counts_length = cursor.u32()
        if counts_length % 10:
            raise ValueError("Statistics channel counts length must be divisible by 10")
        counts_end = cursor.pos + counts_length
        channel_counts: dict[int, int] = {}
        while cursor.pos < counts_end:
            channel_id = cursor.u16()
            if channel_id in channel_counts:
                raise ValueError(f"Statistics repeats Channel {channel_id}")
            channel_counts[channel_id] = cursor.u64()
        cursor.finish()
        state.statistics.append(
            _StatisticsInfo(
                offset=offset,
                message_count=message_count,
                schema_count=schema_count,
                channel_count=channel_count,
                attachment_count=attachment_count,
                metadata_count=metadata_count,
                chunk_count=chunk_count,
                message_start_time=message_start_time,
                message_end_time=message_end_time,
                channel_message_counts=channel_counts,
            )
        )


    def _consume_summary_offset(self, payload: bytearray, offset: int, state: _ParseState) -> None:
        cursor = _Cursor(payload)
        info = _SummaryOffsetInfo(
            record_offset=offset,
            group_opcode=cursor.u8(),
            group_start=cursor.u64(),
            group_length=cursor.u64(),
        )
        cursor.finish()
        state.summary_offsets.append(info)


    @staticmethod
    def _track_summary_group(
        opcode: int, offset: int, total_length: int, state: _ParseState
    ) -> None:
        if state.summary_groups and state.summary_groups[-1].opcode == opcode:
            state.summary_groups[-1].length += total_length
            return
        if opcode in state.summary_group_opcodes:
            raise ValueError(f"Summary opcode 0x{opcode:02x} is not grouped contiguously")
        state.summary_group_opcodes.add(opcode)
        state.summary_groups.append(_SummaryGroup(opcode, offset, total_length))

