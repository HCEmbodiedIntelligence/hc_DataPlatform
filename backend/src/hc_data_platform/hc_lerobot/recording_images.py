"""Index live RGB compressed messages without decoding or retaining camera payloads."""
from io import BytesIO

import struct


class Reader:
    def __init__(self, raw):
        if not isinstance(raw, bytes) or len(raw) < 4 or raw[:2] not in (b'\x00\x00', b'\x00\x01'):
            raise ValueError('unsupported CDR representation')
        self.raw, self.offset = raw, 4
        self.endian = '<' if raw[1] else '>'

    def align(self, size):
        self.offset += (-(self.offset-4)) % size

    def uint(self):
        self.align(4)
        if self.offset+4 > len(self.raw):
            raise ValueError('truncated CDR length')
        value = struct.unpack_from(self.endian+'I', self.raw, self.offset)[0]
        self.offset += 4
        return value

    def string(self):
        count = self.uint()
        end = self.offset+count
        if not count or end > len(self.raw) or self.raw[end-1] != 0:
            raise ValueError('invalid CDR string')
        value = self.raw[self.offset:end-1].decode('utf-8')
        self.offset = end
        return value

    def doubles(self):
        count = self.uint()
        if count:
            self.align(8)
        end = self.offset+8*count
        if end > len(self.raw):
            raise ValueError('truncated CDR double sequence')
        values = struct.unpack_from(self.endian+str(count)+'d', self.raw, self.offset) if count else ()
        self.offset = end
        return values


def header_stamp_ns(raw, msg_type):
    """Read only the unchanged leading Header of standard CDR1 ROS messages."""
    if msg_type != "sensor_msgs/msg/CompressedImage" or not isinstance(raw, bytes) or len(raw) < 12:
        return None
    representation = int.from_bytes(raw[:2], 'big')
    if representation not in (0, 1):
        return None
    sec, nano = struct.unpack_from('<iI' if representation == 1 else '>iI', raw, 4)
    return sec * 1_000_000_000 + nano if sec >= 0 and nano < 1_000_000_000 and (sec or nano) else None


def compressed_fields(raw):
    reader = Reader(raw)
    reader.offset = 12
    frame_id = reader.string()
    image_format = reader.string()
    if 'depth' in image_format.lower():
        raise ValueError('Depth images are not RGB observations')
    size = reader.uint()
    end = reader.offset + size
    if not size or end > len(raw):
        raise ValueError('Invalid ROS CompressedImage data length')
    payload = memoryview(raw)[reader.offset:end]
    stamp = header_stamp_ns(raw, 'sensor_msgs/msg/CompressedImage')
    return frame_id, stamp, payload


def rgb_shape(payload):
    """Read the encoded dimensions just like the live Pillow RGB decoder."""
    from PIL import Image
    # Standard ROS JPEG and PNG dimensions are available in the first few KB.
    # Large EXIF/ICC records may push the JPEG frame header beyond that prefix.
    try:
        with Image.open(BytesIO(payload[:4096])) as image:
            return [image.height, image.width, 3]
    except OSError:
        if len(payload) <= 4096:
            raise
    with Image.open(BytesIO(payload)) as image:
        return [image.height, image.width, 3]


def stage_selected_images(source, staging, topics_by_feature, episodes):
    """Replace selected camera ordinals with shared references to the original encoded images."""
    from mcap.reader import make_reader
    selected = {key: {} for key in topics_by_feature}
    for episode in episodes:
        for row in episode:
            values = row['values']
            for key, paths in selected.items():
                ordinal = values[key]
                if isinstance(ordinal, int):
                    path = paths.get(ordinal)
                    if path is None:
                        path = str(staging / key / f'{ordinal:09d}.image')
                        paths[ordinal] = path
                    values[key] = path
    wanted = {topics_by_feature[key]: paths for key, paths in selected.items() if paths}
    counts = {key: len(paths) for key, paths in selected.items()}
    if not wanted:
        return counts
    ordinal_by_topic = dict.fromkeys(wanted, 0)
    with source.open('rb') as stream:
        for schema, channel, msg in make_reader(stream).iter_messages(topics=list(wanted), log_time_order=True):
            topic = channel.topic
            if channel.message_encoding != 'cdr' or schema is None or schema.name != 'sensor_msgs/msg/CompressedImage':
                continue
            ordinal = ordinal_by_topic[topic]
            ordinal_by_topic[topic] += 1
            path = wanted[topic].pop(ordinal, None)
            if path is not None:
                _, _, payload = compressed_fields(msg.data)
                with open(path, 'wb') as output:
                    output.write(payload)
    if any(wanted.values()):
        raise ValueError('Source MCAP changed during camera selection')
    return counts
