import {
  JOINT_MATCH_MS,
  featureSchema,
  type Feature,
  type McapConfig,
  type MetadataFeatureKey,
  type SchemeDocument,
} from "./contracts";

export const METADATA_FEATURE_OPTIONS: readonly MetadataFeatureKey[] = [
  "head.camera_info",
  "head.extrinsics",
  "left_wrist.camera_info",
  "left_wrist.extrinsics",
  "right_wrist.camera_info",
  "right_wrist.extrinsics",
];
const STANDARD_CAMERAS = new Set(["head", "left_wrist", "right_wrist"]);
const STANDARD_JOINTS = [
  ...["R", "L"].flatMap((side) => Array.from({ length: 7 }, (_, i) => `Joint${i + 1}_${side}`)),
  "leg_1",
  "leg_2",
  "zhi",
];

function defaultCameraSource(id: string): { topic: string; message_type: string } {
  if (STANDARD_CAMERAS.has(id)) {
    return {
      topic: `/observation/cameras/${id}/color/compressed`,
      message_type: "sensor_msgs/msg/CompressedImage",
    };
  }
  if (id.endsWith("_depth") && STANDARD_CAMERAS.has(id.slice(0, -6))) {
    return {
      topic: `/observation/cameras/${id.slice(0, -6)}/depth/compressed`,
      message_type: "sensor_msgs/msg/CompressedImage",
    };
  }
  if (id.startsWith("observation_cameras_") && id.endsWith("_color")) {
    return {
      topic: `/observation/cameras/${id.slice(20, -6)}/color/compressed`,
      message_type: "sensor_msgs/msg/CompressedImage",
    };
  }
  return { topic: `/camera/${id}/image`, message_type: "sensor_msgs/msg/Image" };
}

function defaultMetadataTopic(field: MetadataFeatureKey): string {
  const [cam, kind] = field.split(".") as [string, string];
  return `/observation/cameras/${cam}/${kind}`;
}

export function standard22TopicPreset(): {
  features: Record<string, Feature>;
  metadata_features: MetadataFeatureKey[];
} {
  const features: Record<string, Feature> = {
    "observation.state": {
      ...newFeature("state"),
      dtype: "float64",
      shape: [17],
      names: [...STANDARD_JOINTS],
      units: STANDARD_JOINTS.map(() => "rad"),
    },
    action: {
      ...newFeature("action"),
      dtype: "float64",
      shape: [17],
      names: [...STANDARD_JOINTS],
      units: STANDARD_JOINTS.map(() => "rad"),
    },
    "action.hand.right": {
      ...newFeature("numeric"),
      dtype: "float64",
      shape: [1],
      names: ["right_gripper"],
      units: ["command"],
    },
    "action.hand.left": {
      ...newFeature("numeric"),
      dtype: "float64",
      shape: [1],
      names: ["left_gripper"],
      units: ["command"],
    },
  };
  for (const cam of ["head", "left_wrist", "right_wrist"] as const) {
    const required = cam === "head";
    const height = cam === "head" ? 400 : 480;
    features[`observation.images.${cam}`] = {
      ...newFeature("rgb"),
      shape: [height, 640, 3],
      names: ["height", "width", "channels"],
      required,
    };
    features[`observation.images.${cam}_depth`] = {
      ...newFeature("depth"),
      dtype: "video",
      shape: [height, 640, 1],
      names: ["height", "width", "channels"],
      required,
    };
  }
  for (const name of [
    "observation.left_arm.pose",
    "observation.right_arm.pose",
    "action.left_arm.pose",
    "action.right_arm.pose",
  ]) {
    features[name] = {
      ...newFeature("numeric"),
      dtype: "float64",
      shape: [7],
      names: ["x", "y", "z", "qx", "qy", "qz", "qw"],
      units: ["m", "m", "m", "1", "1", "1", "1"],
      required: false,
    };
  }
  for (const name of ["observation.left_arm.twist", "observation.right_arm.twist"]) {
    features[name] = {
      ...newFeature("numeric"),
      dtype: "float64",
      shape: [6],
      names: ["vx", "vy", "vz", "wx", "wy", "wz"],
      units: ["m/s", "m/s", "m/s", "rad/s", "rad/s", "rad/s"],
      required: false,
    };
  }
  return {
    features,
    metadata_features: [...METADATA_FEATURE_OPTIONS],
  };
}
import { qualityPolicySchema } from "./quality-contract";
export function newFeature(role: Feature["role"]): Feature {
  return {
    dtype: role === "rgb" ? "video" : "float32",
    shape: role === "rgb" ? [1, 1, 3] : role === "depth" ? [1, 1] : [1],
    names: role === "state" || role === "action" ? [""] : null,
    units: role === "state" || role === "action" ? [""] : [],
    role,
    required: true,
    missing: "presence_and_validity",
    validity_feature: null,
    media: {},
  };
}
export function emptyDocument(): SchemeDocument {
  return normalizeAdapters({
    input_mode: "AUTO",
    name: "",
    description: "",
    software: "",
    model_version_ids: [],
    annotation_tags: [],
    adapters: [
      {
        source_format: "LEROBOT_V3",
        parser_version: "lerobot-v3/1",
        codebase_version: "v3.0",
        feature_sources: {},
      },
    ],
    output: {
      algorithm: "capture-structure/v1",
      metadata_features: [],
      validity_max_age_ms: 50,
      frequency_hz: null,
      frequency_policy: "PRESERVE",
      time_source: "FRAME_TIMESTAMP",
      features: {
        "observation.state": newFeature("state"),
        action: newFeature("action"),
      },
    },
    quality_policy: qualityPolicySchema.parse({}),
  });
}
export function restoreBundleDraft(doc: SchemeDocument): SchemeDocument {
  const bundle = doc.adapters.find((a) => a.source_format === "CAPTURE_BUNDLE");
  const native = doc.adapters.find((a) => a.source_format === "MCAP");
  if (doc.input_mode !== "EXPLICIT" || doc.output.algorithm !== "capture-structure/v3" ||
      !native?.configuration.normalization || !bundle || bundle.configuration.normalization) return doc;

  // Older editors created an empty bundle configuration when the native source
  // already described the device. Keep any source fields entered before reload.
  const inherited = structuredClone(native.configuration);
  const entered = bundle.configuration;
  const configuration: McapConfig = {
    ...inherited,
    state_topic: entered.state_topic || inherited.state_topic,
    action_topic: entered.action_topic || inherited.action_topic,
    primary_camera: entered.primary_camera || inherited.primary_camera,
    depth_scale_m_per_unit: entered.depth_scale_m_per_unit ?? inherited.depth_scale_m_per_unit,
    depth_unit_evidence: entered.depth_unit_evidence || inherited.depth_unit_evidence,
    cameras: entered.cameras.map((camera) => {
      const source = inherited.cameras.find((c) => c.camera_id === camera.camera_id);
      return { ...camera, topic: camera.topic || source?.topic || "",
        message_type: camera.message_type || source?.message_type || "" };
    }),
    numeric_sources: { ...inherited.numeric_sources, ...entered.numeric_sources },
  };
  return { ...doc, adapters: doc.adapters.map((a) => a === bundle ? { ...bundle, configuration } : a) };
}

export function mcapConfiguration(
  doc: SchemeDocument,
  format: "MCAP" | "CAPTURE_BUNDLE" = "MCAP",
): McapConfig {
  const automatic = doc.input_mode === "AUTO";
  const old = doc.adapters.find(
    (a) => a.source_format === (automatic ? "MCAP" : format),
  );
  if (!old && !automatic && format === "CAPTURE_BUNDLE" && doc.output.algorithm === "capture-structure/v3" &&
      doc.adapters.some((a) => a.source_format === "MCAP")) {
    return structuredClone(mcapConfiguration(doc, "MCAP"));
  }
  const previous =
    old && old.source_format !== "LEROBOT_V3" ? old.configuration : null;
  const cameras: McapConfig["cameras"] = Object.entries(doc.output.features)
    .filter(([, feature]) => feature.role === "rgb" || feature.role === "depth")
    .map(([name, feature]) => {
      const id = name.replace(/^observation.images\./, "");
      const mapping = previous?.cameras.find(
        (camera) => camera.camera_id === id,
      );
      const autoSource = defaultCameraSource(id);
      return {
        camera_id: id,
        topic: mapping?.topic ?? (automatic ? autoSource.topic : ""),
        message_type: mapping?.message_type ?? (automatic ? autoSource.message_type : ""),
        kind: feature.role as "rgb" | "depth",
        required: feature.required,
      };
    });
  const state = Object.values(doc.output.features).find(
    (f) => f.role === "state",
  );
  const action = Object.values(doc.output.features).find(
    (f) => f.role === "action",
  );
  const baseConfig =
    old && old.source_format !== "LEROBOT_V3"
      ? (() => {
          const copy = { ...old.configuration };
          delete copy.metadata_sources;
          return copy;
        })()
      : {
          collection_mode: "JOINT_ONLY" as const,
          time_source: "STATE_LOG_TIME" as const,
          cameras: [],
          state_topic: null,
          action_topic: null,
          primary_camera: null,
          depth_scale_m_per_unit: null,
          depth_unit_evidence: null,
          derive_action_from_next_state: false,
          maximum_time_error_ms: 50,
          alignment_policy: "PRESERVE" as const,
        };
  const metadataSources = doc.output.metadata_features.length
    ? Object.fromEntries(
        doc.output.metadata_features.map((field) => [
          field,
          previous?.metadata_sources?.[field] ?? defaultMetadataTopic(field),
        ]),
      )
    : undefined;
  return {
    ...baseConfig,
    ...(metadataSources ? { metadata_sources: metadataSources } : {}),
    ...(previous?.semantic_output || automatic || ["capture-structure/v2", "capture-structure/v3"].includes(doc.output.algorithm)
      ? {
          semantic_output: doc.output,
          numeric_sources: Object.fromEntries(
            Object.entries(previous?.numeric_sources ?? {}).filter(
              ([name]) => name in doc.output.features,
            ),
          ),
        }
      : {}),
    fps: doc.output.frequency_hz,
    maximum_time_error_ms: previous?.normalization
      ? JOINT_MATCH_MS
      : doc.output.validity_max_age_ms ?? previous?.maximum_time_error_ms ?? 50,
    cameras,
    collection_mode: cameras.length ? "RGB" : "JOINT_ONLY",
    primary_camera: cameras.some(
      (camera) =>
        camera.topic === previous?.primary_camera && camera.kind === "rgb",
    )
      ? previous!.primary_camera
      : null,
    joint_names:
      previous?.joint_names ?? (Array.isArray(state?.names) ? state.names : []),
    joint_units: previous?.joint_units ?? state?.units ?? [],
    state_joint_names: Array.isArray(state?.names) ? state.names : [],
    state_joint_units: state?.units ?? [],
    action_joint_names: Array.isArray(action?.names) ? action.names : [],
    action_joint_units: action?.units ?? [],
    ...(automatic
      ? {
          state_topic: previous?.state_topic ?? "/observation/joint_states",
          action_topic: previous?.action_topic ?? "/action/joint_states",
          time_source: "STATE_LOG_TIME" as const,
          alignment_policy: "FIXED_GRID" as const,
          primary_camera: null,
          numeric_sources: Object.fromEntries(
            Object.entries(doc.output.features)
              .filter(
                ([name, f]) =>
                  !["state", "action", "rgb", "depth"].includes(f.role) &&
                  !Object.values(doc.output.features).some((field) => field.validity_feature === name) &&
                  ![
                    "observation.source_time",
                    "observation.source_age",
                    "observation.source_available",
                    "observation.source_valid",
                    "observation.recording_time",
                  ].includes(name),
              )
              .map(([name, f]) => [
                name,
                previous?.numeric_sources?.[name] ??
                (name === "action.hand.right" || name === "action.hand.left"
                  ? {
                      topic: `/action/${name.endsWith("right") ? "right" : "left"}_hand/joint_states`,
                      message_type: "sensor_msgs/msg/JointState",
                      fields: ["position.gripper_bin"],
                    }
                  : {
                      topic: "/" + name.replaceAll(".", "/"),
                      message_type:
                        name === "action.base.velocity" || name.endsWith(".twist")
                          ? "geometry_msgs/msg/TwistStamped"
                          : name.endsWith(".pose") || name.endsWith(".ee_pose")
                            ? "geometry_msgs/msg/PoseStamped"
                            : "std_msgs/msg/Float64MultiArray",
                      fields:
                        name === "action.base.velocity" || name.endsWith(".twist")
                          ? ["linear", "angular"].flatMap((part) =>
                              ["x", "y", "z"].map(
                                (axis) => `twist.${part}.${axis}`,
                              ),
                            )
                          : name.endsWith(".pose") || name.endsWith(".ee_pose")
                            ? [
                                "pose.position.x",
                                "pose.position.y",
                                "pose.position.z",
                                "pose.orientation.x",
                                "pose.orientation.y",
                                "pose.orientation.z",
                                "pose.orientation.w",
                              ]
                            : Array.from(
                                { length: f.shape[0] ?? 1 },
                                (_, i) => `data.${i}`,
                              ),
                    }),
              ]),
          ),
        }
      : {}),
  };
}
export function schemePostprocessingRules(doc: SchemeDocument) {
  const order = ["MCAP", "CAPTURE_BUNDLE", "LEROBOT_V3"] as const;
  for (const fmt of order) {
    const adapter = doc.adapters.find((a) => a.source_format === fmt);
    if (!adapter) continue;
    const rules =
      adapter.source_format === "LEROBOT_V3"
        ? adapter.postprocessing_rules
        : adapter.configuration.postprocessing_rules;
    if (rules?.version === 2) return rules;
  }
  for (const adapter of doc.adapters) {
    const rules =
      adapter.source_format === "LEROBOT_V3"
        ? adapter.postprocessing_rules
        : adapter.configuration.postprocessing_rules;
    if (rules) return rules;
  }
  return null;
}

const JOINT_EDIT_KINDS = new Set([
  "zero_joints",
  "action_from_state",
  "fill_position",
  "fill_initial_action",
  "fill_action_from_next_frame",
  "generate_action",
]);

function v2NeedsSemanticOutput(rules: NonNullable<ReturnType<typeof schemePostprocessingRules>>): boolean {
  return (
    rules.version === 2 &&
    rules.rules.some((op) => (op.enabled ?? true) && JOINT_EDIT_KINDS.has(op.kind))
  );
}

export function normalizeAdapters(doc: SchemeDocument): SchemeDocument {
  const features = { ...doc.output.features };
  for (const [name, feature] of Object.entries(features)) {
    if (feature.required_axes == null) continue;
    const mask = feature.validity_feature || `${name}.valid`;
    features[name] = { ...feature, validity_feature: mask };
    features[mask] = { ...newFeature("validity"), dtype: "bool", shape: feature.shape, names: feature.names };
  }
  doc = {
    ...doc,
    output: {
      ...doc.output,
      features,
      algorithm:
        Object.values(features).some((f) => f.required_axes != null) ||
        (doc.output.algorithm === "capture-structure/v1" && doc.output.metadata_features.length > 0)
          ? "capture-structure/v2"
          : doc.output.algorithm,
    },
  };

  const unified = schemePostprocessingRules(doc);
  const unifiedV2 = unified?.version === 2 ? unified : null;
  if (doc.input_mode === "AUTO") {
    const rawConfiguration = mcapConfiguration(doc);
    const configuration =
      unifiedV2 && !rawConfiguration.postprocessing_rules
        ? { ...rawConfiguration, postprocessing_rules: structuredClone(unifiedV2) }
        : rawConfiguration;
    const bundleConfiguration = structuredClone(configuration);
    const lerobot = doc.adapters.find((a) => a.source_format === "LEROBOT_V3");
    return {
      ...doc,
      adapters: [
        {
          source_format: "LEROBOT_V3",
          parser_version: "lerobot-v3/1",
          codebase_version: "v3.0",
          feature_sources: Object.fromEntries(
            Object.entries(lerobot?.feature_sources ?? {}).filter(
              ([name]) => name in doc.output.features,
            ),
          ),
          ...(configuration.postprocessing_rules
            ? { postprocessing_rules: configuration.postprocessing_rules }
            : {}),
        },
        {
          source_format: "MCAP",
          parser_version: doc.output.algorithm === "capture-structure/v3" ? "native-mcap-recording/4" as const : doc.output.algorithm === "capture-structure/v2" ? "native-mcap-recording/3" : "native-mcap-recording/2",
          configuration,
        },
        {
          source_format: "CAPTURE_BUNDLE",
          parser_version: "capture-bundle/1",
          configuration: bundleConfiguration,
        },
      ],
    };
  }
  const needsSemantic = unifiedV2 ? v2NeedsSemanticOutput(unifiedV2) : false;
  return {
    ...doc,
    adapters: doc.adapters.map((adapter) => {
      if (adapter.source_format === "LEROBOT_V3") {
        const lerobotRules = adapter.postprocessing_rules ?? unifiedV2;
        return {
          ...adapter,
          feature_sources: Object.fromEntries(
            Object.entries(adapter.feature_sources).filter(
              ([name]) => name in doc.output.features,
            ),
          ),
          ...(lerobotRules ? { postprocessing_rules: structuredClone(lerobotRules) } : {}),
        };
      }
      const nextCfg = mcapConfiguration(doc, adapter.source_format);
      const syncedCfg =
        unifiedV2 &&
        !nextCfg.postprocessing_rules &&
        (nextCfg.semantic_output != null || !needsSemantic)
          ? { ...nextCfg, postprocessing_rules: structuredClone(unifiedV2) }
          : nextCfg;
      if (adapter.source_format === "MCAP") {
        return {
          ...adapter,
          parser_version:
            doc.output.algorithm === "capture-structure/v3"
              ? ("native-mcap-recording/4" as const)
              : doc.output.algorithm === "capture-structure/v2"
                ? ("native-mcap-recording/3" as const)
                : adapter.parser_version,
          configuration: syncedCfg,
        };
      }
      return {
        ...adapter,
        configuration: syncedCfg,
      };
    }),
  };
}
export function validateEditor(doc: SchemeDocument): string[] {
  const errors: string[] = [];
  if (!doc.name.trim()) errors.push("请输入方案名称");
  if (!doc.adapters.length) errors.push("至少选择一种输入格式");
  if (!Object.keys(doc.output.features).length)
    errors.push("至少定义一个数据字段");
  for (const [key, f] of Object.entries(doc.output.features)) {
    if (
      !key.trim() ||
      key.startsWith("__hc_") ||
      !featureSchema.safeParse(f).success
    )
      errors.push(`${key}：字段名称、类型和维度必须有效`);
    if (["state", "action"].includes(f.role)) {
      if (
        !Array.isArray(f.names) ||
        f.names.length !== f.shape[0] ||
        f.names.some((n) => !n.trim()) ||
        new Set(f.names).size !== f.names.length
      )
        errors.push(`${key}：按实际顺序填写不重复的关节名称`);
      if (
        f.units.length !== f.shape[0] ||
        f.units.some((u) =>
          ["", "unknown", "未知"].includes(u.trim().toLowerCase()),
        )
      )
        errors.push(`${key}：每个关节必须明确单位，不从维数推测`);
    }
    if (
      f.validity_feature &&
      (doc.output.features[f.validity_feature]?.role !== "validity" ||
        !doc.output.features[f.validity_feature]?.required)
    )
      errors.push(`${key}：有效性字段必须指向必需的 validity 字段`);
  }
  for (const mcap of doc.adapters) {
    if (mcap.source_format === "LEROBOT_V3") continue;
    if (!mcap.configuration.state_topic || !mcap.configuration.action_topic)
      errors.push("请明确 MCAP 状态和动作来源话题");
    if (
      mcap.configuration.time_source === "RGB_LOG_TIME" &&
      !mcap.configuration.primary_camera
    )
      errors.push(
        "使用相机时间轴时，请选择真实主相机；无相机时请选择状态消息记录时间",
      );
    for (const camera of mcap.configuration.cameras) {
      if (!camera.topic.trim() || !camera.message_type.trim())
        errors.push(`${camera.camera_id}：请填写真实相机话题及消息类型`);
      if ((camera.kind === "depth") !== camera.camera_id.endsWith("_depth"))
        errors.push(
          `${camera.camera_id}：深度相机名称须以 _depth 结尾，RGB 相机不可使用该后缀`,
        );
    }
  }
  return errors;
}
export function candidateFromInfo(
  doc: SchemeDocument,
  info: Record<string, unknown>,
): SchemeDocument {
  const features: Record<string, Feature> = {};
  for (const [name, raw] of Object.entries(
    (info.features ?? {}) as Record<string, Record<string, unknown>>,
  )) {
    if (
      [
        "index",
        "frame_index",
        "episode_index",
        "task_index",
        "timestamp",
      ].includes(name)
    )
      continue;
    const role =
      name === "observation.state"
        ? "state"
        : name === "action"
          ? "action"
          : name.startsWith("observation.images.")
            ? (raw.info as Record<string, unknown> | undefined)?.[
                "video.is_depth_map"
              ] === true
              ? "depth"
              : "rgb"
            : [
                  "observation.source_available",
                  "observation.source_valid",
                ].includes(name)
              ? "validity"
              : [
                    "observation.source_time",
                    "observation.recording_time",
                  ].includes(name)
                ? "timestamp"
                : "numeric";
    const shape = Array.isArray(raw.shape) ? raw.shape.map(Number) : [1];
    const names = Array.isArray(raw.names) ? raw.names.map(String) : null;
    features[name] = {
      ...newFeature(role),
      dtype: String(raw.dtype ?? ""),
      shape,
      names,
      units: Array.isArray(raw.units)
        ? raw.units.map(String)
        : role === "state" || role === "action"
          ? (Array(shape[0]).fill("") as string[])
          : [],
      media: (raw.info ?? {}) as Feature["media"],
    };
  }
  return normalizeAdapters({
    ...doc,
    adapters: [
      {
        source_format: "LEROBOT_V3",
        parser_version: "lerobot-v3/1",
        codebase_version: "v3.0",
        feature_sources: {},
      },
    ],
    output: {
      ...doc.output,
      frequency_hz: null,
      time_source: "FRAME_TIMESTAMP",
      features,
    },
  });
}
