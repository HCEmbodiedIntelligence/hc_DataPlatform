# 数据接入与采集契约 (`ingest`)

本模块提供数据接入域的基础模型、存储端口与设备采集事实接口；第一代 `upload-sessions` / `hc-offline-import` 已下线，当前浏览器及机器人数据上传由以下第二代路径承载：

- `continuous_recordings`：连续长时录制与分片上传；
- `lerobot_imports`：LeRobot / 原始 MCAP / ROS bag 目录上传与处理；
- `robot_ingest`：机器人直连上传与 `ingest.robot_ingest_assets` 登记。

## 模块职责

- `router.py` / `device_facts.py`：提供 `/device-capture-facts`（`recordDeviceCaptureFact`）设备采集与落盘事实记录接口；
- `raw_sources.py` / `upload_batches.py`：维护原始数据来源记录（`RawSourceRepository`）与上传批次记录；
- `models.py` / `upload_primitives.py` / `ports.py`：共享标识符、`RolloutManifestV1` 清单模型、CRC64/分片原语与对象存储端口抽象（单元测试使用 `InMemoryObjectStorage`，生产通过 `HC_OBJECT_STORE_PROVIDER=oss` 对接阿里云 OSS）。
