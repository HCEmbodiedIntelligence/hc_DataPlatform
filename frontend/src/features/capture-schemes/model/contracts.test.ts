import { initialRows, parseRow } from "./rule-options";
import { postprocessingRulesSchema } from "./contracts";
import { robotConfigPath } from "../components/associations/RobotProcessingLink";
import { describe, expect, it } from "vitest";
import {
  candidateFromInfo,
  validateEditor,
  mcapConfiguration,
  newFeature,
  normalizeAdapters,
  standard22TopicPreset,
} from "./editor-model";
import {
  presenceLabel,
  structureDiff,
  captureProblemLabels,
} from "./presentation";
import { safeReturnTo, schemeLibraryPath, draftKey } from "./navigation";
import { fixtureDocument } from "../testing/fixtures.test-support";
import { documentSchema, mcapConfigSchema } from "./contracts";
import { buildPageCatalog } from "../../../shared/routing/page-descriptor";
import { page as schemes } from "../../../pages/p24-capture-schemes/routes";
import { page as models } from "../../../pages/p14-robot-models/routes";
import { page as robots } from "../../../pages/p15-robots/routes";
describe("shared capture contracts", () => {
  it("keeps the governance order and allocates a new page id", () => {
    expect(
      buildPageCatalog([robots, schemes, models]).navigation[0]?.items.map(
        (i) => i.label,
      ),
    ).toEqual(["机器人模型", "采集方案", "机器人实例"]);
    expect(schemes.id).toBe("P24");
  });
  it.each([
    "https://evil.test",
    "//evil.test",
    "/\\evil.test",
    "/%2fevil.test",
    "/ingest/sources\n//evil.test",
    "javascript:alert(1)",
    "/unknown",
    "/settings/robot-instances/%5cevil",
  ])("rejects unsafe return %s", (value) =>
    expect(safeReturnTo(value)).toBeNull(),
  );
  it("keeps internal query and range context", () => {
    const path = "/ingest/sources?robot.wizard=new&robot.q=X1";
    expect(safeReturnTo(path)).toBe(path);
    expect(
      new URL(schemeLibraryPath(path), "https://local").searchParams.get(
        "returnTo",
      ),
    ).toBe(path);
    expect(
      draftKey("task", {
        organizationId: "a",
        projectId: "b",
        regionCode: "global",
      }),
    ).not.toBe(
      draftKey("task", {
        organizationId: "a",
        projectId: "c",
        regionCode: "global",
      }),
    );
  });
  it("preserves 15 Hz and independent state/action axes; never guesses units", () => {
    const doc = fixtureDocument();
    expect(validateEditor(doc)).toEqual([]);
    doc.output.features.action!.units = [""];
    expect(validateEditor(doc).join()).toContain("明确单位");
    const candidate = candidateFromInfo(doc, {
      fps: 15,
      features: {
        action: { dtype: "float32", shape: [2], names: ["b", "a"] },
        timestamp: { dtype: "float32", shape: [1] },
        frame_index: { dtype: "int64", shape: [1] },
      },
    });
    expect(candidate.output.features.action?.names).toEqual(["b", "a"]);
    expect(candidate.output.features.action?.units).toEqual(["", ""]);
    expect(candidate.output.frequency_hz).toBeNull();
    expect(Object.keys(candidate.output.features)).toEqual(["action"]);
  });
  it("shows ordered names, units and required camera changes explicitly", () => {
    const before = fixtureDocument(),
      after = fixtureDocument();
    after.output.features["observation.state"]!.names = ["right", "left"];
    after.output.features.action!.units = ["mm"];
    expect(structureDiff(before, after).map((d) => d.path)).toEqual([
      "output.features.action.units",
      "output.features.observation.state.names",
    ]);
  });
  it("distinguishes absence, real zero, damaged data and annotation configuration", () => {
    expect(presenceLabel(null)).toBe("未采集");
    expect(presenceLabel(0)).toBe("0");
    expect(captureProblemLabels.CAPTURE_SOURCE_INVALID).toContain("损坏");
    expect(captureProblemLabels.ANNOTATION_PENDING).toBe("标注待配置");
  });
});

it("routes legacy raw links to shared association management and rejects external return", () => {
  expect(robotConfigPath("r1", "https://evil.test")).toBe(
    "/settings/robot-instances?robot=r1&section=processing",
  );
});

it("builds the processing terminal MCAP contract with separate layouts at 15 Hz", () => {
  const doc = fixtureDocument();
  const config = mcapConfiguration(doc);
  config.state_topic = "/state";
  config.action_topic = "/action";
  doc.adapters = [
    {
      source_format: "MCAP",
      parser_version: "native-mcap-recording/2",
      configuration: config,
    },
  ];
  expect(validateEditor(doc)).toEqual([]);
  expect(config.state_joint_names).toEqual(["left", "right"]);
  expect(config.action_joint_names).toEqual(["grip"]);
  expect(config.action_joint_units).toEqual(["m"]);
  expect(config.fps).toBe(15);
});

it("uses the backend frequency policy default for sparse MCAP semantic outputs", () => {
  const doc = fixtureDocument();
  const { algorithm, features, time_source } = doc.output;
  const semantic_output = { algorithm, features, time_source };
  const config = { ...mcapConfiguration(doc), semantic_output };
  expect(mcapConfigSchema.parse(config).semantic_output?.frequency_policy).toBe("PRESERVE");
  expect(mcapConfigSchema.safeParse({
    ...config,
    semantic_output: { ...semantic_output, frequency_policy: "FIXED_GRID" },
  }).success).toBe(false);
});

it.each([
  {},
  { "head.camera_info": "/camera/info" },
  { "head.extrinsics": "/tf_static" },
  { "head.camera_info": "/camera/info", "head.extrinsics": "/tf_static" },
  { "left_wrist.camera_info": "/left/info", "right_wrist.extrinsics": "/right/extrinsics" },
])("preserves the configured subset of camera metadata sources %j", (sources) => {
  const config = { ...mcapConfiguration(fixtureDocument()), metadata_sources: sources };
  expect(mcapConfigSchema.parse(config).metadata_sources).toEqual(sources);
});

it.each([{ unknown: "/topic" }, { "head.invalid": "/camera/info" }, { "head.extrinsics": 42 }])(
  "rejects invalid camera metadata sources %j",
  (sources) => {
    const config = { ...mcapConfiguration(fixtureDocument()), metadata_sources: sources };
    expect(mcapConfigSchema.safeParse(config).success).toBe(false);
  },
);

it("rejects internal traversal to an unregistered return target", () => {
  expect(safeReturnTo("/settings/robot-instances/../../unknown")).toBeNull();
});

it("keeps camera requirements and adapter sources aligned when definitions change", () => {
  const doc = fixtureDocument();
  const name = "observation.images.head";
  doc.output.features[name] = newFeature("rgb");
  const configuration = mcapConfiguration(doc);
  configuration.cameras[0]!.topic = "/head";
  configuration.cameras[0]!.message_type = "sensor_msgs/msg/Image";
  configuration.primary_camera = "/head";
  configuration.time_source = "RGB_LOG_TIME";
  doc.adapters.push({
    source_format: "MCAP",
    parser_version: "native-mcap-recording/2",
    configuration,
  });
  doc.output.features[name]!.required = false;
  expect(mcapConfiguration(doc).cameras[0]).toMatchObject({
    required: false,
    topic: "/head",
  });
  doc.adapters[0] = {
    source_format: "LEROBOT_V3",
    parser_version: "lerobot-v3/1",
    codebase_version: "v3.0",
    feature_sources: { [name]: "camera.head", action: "robot.action" },
  };
  delete doc.output.features[name];
  const normalized = normalizeAdapters(doc);
  expect(normalized.adapters[0]).toMatchObject({
    feature_sources: { action: "robot.action" },
  });
  expect(normalized.adapters[1]).toMatchObject({
    configuration: {
      cameras: [],
      primary_camera: null,
      collection_mode: "JOINT_ONLY",
    },
  });
  expect(validateEditor(normalized).join()).toContain("请选择状态消息记录时间");
});

it.each(["MCAP", "CAPTURE_BUNDLE"] as const)(
  "retains %s shared output and numeric sources through load, edit and save",
  (format) => {
    const doc = fixtureDocument();
    const feature = "observation.base_pose";
    doc.output.features[feature] = newFeature("numeric");
    const mapping = {
      topic: "/base/pose",
      message_type: "geometry_msgs/msg/PoseStamped",
      fields: ["pose.position.x"],
    };
    const configuration = {
      ...mcapConfiguration(doc),
      joint_names: [],
      joint_units: [],
      state_topic: "/state",
      action_topic: "/action",
      semantic_output: structuredClone(doc.output),
      numeric_sources: { [feature]: mapping },
      alignment_policy: "FIXED_GRID" as const,
    };
    doc.adapters.push(
      format === "MCAP"
        ? {
            source_format: format,
            parser_version: "native-mcap-recording/2",
            configuration,
          }
        : {
            source_format: format,
            parser_version: "capture-bundle/1",
            configuration,
          },
    );
    const loaded = documentSchema.parse(doc);
    loaded.output.frequency_hz = 30;
    loaded.output.features[feature]!.units = ["m"];
    const saved = documentSchema.parse(normalizeAdapters(loaded));
    expect(saved.adapters[1]).toMatchObject({
      configuration: {
        fps: 30,
        joint_names: [],
        joint_units: [],
        alignment_policy: "FIXED_GRID",
        numeric_sources: { [feature]: mapping },
        semantic_output: saved.output,
      },
    });
    expect(validateEditor(saved)).toEqual([]);
    delete loaded.output.features[feature];
    expect(normalizeAdapters(loaded).adapters[1]).toMatchObject({
      configuration: {
        numeric_sources: {},
        semantic_output: loaded.output,
      },
    });
  },
);

it("round-trips dagger cleanup independently of joint mappings", () => {
  const cfg = { ...mcapConfiguration(fixtureDocument()), joint_names: [], action_joint_names: [], state_joint_names: [] };
  const rows = initialRows(cfg);
  expect(rows.find((row) => row.kind === "clean_dagger_intervals")?.enabled).toBe(false);
  const rules = rows.map((row) => parseRow({ ...row, enabled: row.kind === "clean_dagger_intervals" }, cfg));
  const saved = postprocessingRulesSchema.parse({ version: 2, rules });
  expect(initialRows({ ...cfg, postprocessing_rules: saved }).filter((row) => row.enabled).map((row) => row.kind))
    .toEqual(["clean_dagger_intervals"]);
});

it("round-trips the optional hand rule without enabling it in old plans", () => {
  const cfg = mcapConfiguration(fixtureDocument());
  const mapped = {
    ...cfg,
    numeric_sources: {
      "action.hand.left": {
        topic: "/action/left_hand/joint_states", fields: ["position.gripper"], message_type: "sensor_msgs/msg/JointState",
      },
    },
  };
  const rows = initialRows(mapped);
  expect(rows.find((row) => row.kind === "forward_fill_hands")?.enabled).toBe(false);
  const rules = rows.map((row) => parseRow({ ...row, enabled: row.kind === "forward_fill_hands" }, mapped));
  const saved = postprocessingRulesSchema.parse({version: 2, rules});
  const hand = initialRows({...mapped, postprocessing_rules: saved}).find((row) => row.kind === "forward_fill_hands")!;
  expect(hand.enabled).toBe(true);
  expect(() => parseRow(hand, {...cfg, numeric_sources: {}})).toThrow("映射左手或右手指令");
});

it("round-trips short state and action interpolation as an optional rule", () => {
  const cfg = mcapConfiguration(fixtureDocument());
  const rows = initialRows(cfg);
  expect(rows.find((r) => r.kind === "interpolate_short_gaps")?.enabled).toBe(false);
  const rules = rows.map((r) => parseRow({ ...r, enabled: r.kind === "interpolate_short_gaps" }, cfg));
  const saved = postprocessingRulesSchema.parse({ version: 2, rules });
  expect(initialRows({ ...cfg, postprocessing_rules: saved }).filter((r) => r.enabled).map((r) => r.kind))
    .toEqual(["interpolate_short_gaps"]);
});


it("builds 22-topic AUTO defaults and upgrades v1 to v2 when metadata_features are declared", () => {
  const doc = fixtureDocument();
  const preset = standard22TopicPreset();
  doc.input_mode = "AUTO";
  doc.output.features = preset.features;
  doc.output.metadata_features = preset.metadata_features;
  const normalized = normalizeAdapters(doc);
  expect(normalized.output.algorithm).toBe("capture-structure/v2");
  const cfg = mcapConfiguration(normalized);
  const cams = Object.fromEntries(cfg.cameras.map((c) => [c.camera_id, c]));
  expect(cams.head?.topic).toBe("/observation/cameras/head/color/compressed");
  expect(cams.left_wrist_depth?.topic).toBe("/observation/cameras/left_wrist/depth/compressed");
  expect(cams.left_wrist?.required).toBe(false);
  expect(cfg.numeric_sources?.["observation.left_arm.pose"]?.message_type).toBe("geometry_msgs/msg/PoseStamped");
  expect(cfg.numeric_sources?.["observation.right_arm.twist"]?.message_type).toBe("geometry_msgs/msg/TwistStamped");
  expect(cfg.numeric_sources?.["action.hand.right"]).toEqual({
    topic: "/action/right_hand/joint_states",
    message_type: "sensor_msgs/msg/JointState",
    fields: ["position.gripper_bin"],
  });
  expect(cfg.metadata_sources).toEqual({
    "head.camera_info": "/observation/cameras/head/camera_info",
    "head.extrinsics": "/observation/cameras/head/extrinsics",
    "left_wrist.camera_info": "/observation/cameras/left_wrist/camera_info",
    "left_wrist.extrinsics": "/observation/cameras/left_wrist/extrinsics",
    "right_wrist.camera_info": "/observation/cameras/right_wrist/camera_info",
    "right_wrist.extrinsics": "/observation/cameras/right_wrist/extrinsics",
  });
});

it("accepts legacy independent_ban_command and head.calibration metadata", () => {
  const doc = fixtureDocument();
  doc.output.algorithm = "capture-structure/v3";
  doc.output.metadata_features = ["head.calibration", "head.extrinsics"];
  doc.output.normalization = {
    profile: "hc_tj_17dof/v1",
    clock_domain: "ros_system_time",
    clock_evidence: "legacy task24",
    capture_clock: "header_stamp",
    waist_fallback_ms: 20,
    invalid_action: "drop",
    camera_mode: "legacy_reference",
    hand_encoding: "independent_ban_command",
  };
  const cfg = {
    ...mcapConfiguration(doc),
    normalization: doc.output.normalization,
    metadata_sources: {
      "head.calibration": "/observation/cameras/head/calibration",
      "head.extrinsics": "/observation/cameras/head/extrinsics",
    },
  };
  expect(mcapConfigSchema.parse(cfg).normalization?.hand_encoding).toBe("independent_ban_command");
  expect(mcapConfigSchema.parse(cfg).metadata_sources?.["head.calibration"]).toBe("/observation/cameras/head/calibration");
});


it("propagates postprocessing_rules to MCAP, CAPTURE_BUNDLE, and LEROBOT_V3 adapters", () => {
  const doc = fixtureDocument();
  doc.input_mode = "AUTO";
  const cfg = mcapConfiguration(doc);
  const rules = {
    version: 2 as const,
    rules: [
      { kind: "zero_joints" as const, enabled: true, axes: ["head_1"] },
      { kind: "action_from_state" as const, enabled: true, axes: ["Joint1_L"], match: "at_or_after" as const },
    ],
  };
  doc.output.features["observation.state"] = {
    role: "state",
    dtype: "float64",
    shape: [2],
    names: ["head_1", "Joint1_L"],
    units: ["rad", "rad"],
    required: true,
    missing: "presence_and_validity",
    validity_feature: null,
    media: {},
  };
  doc.output.features["action"] = {
    role: "action",
    dtype: "float64",
    shape: [2],
    names: ["head_1", "Joint1_L"],
    units: ["rad", "rad"],
    required: true,
    missing: "presence_and_validity",
    validity_feature: null,
    media: {},
  };
  doc.adapters = [
    {
      source_format: "MCAP",
      parser_version: "native-mcap-recording/3",
      configuration: {
        ...cfg,
        state_joint_names: ["head_1", "Joint1_L"],
        state_joint_units: ["rad", "rad"],
        action_joint_names: ["head_1", "Joint1_L"],
        action_joint_units: ["rad", "rad"],
        postprocessing_rules: rules,
      },
    },
  ];
  const normalized = normalizeAdapters(doc);
  const lerobot = normalized.adapters.find((a) => a.source_format === "LEROBOT_V3");
  const mcap = normalized.adapters.find((a) => a.source_format === "MCAP");
  const bundle = normalized.adapters.find((a) => a.source_format === "CAPTURE_BUNDLE");
  expect(lerobot?.source_format === "LEROBOT_V3" ? lerobot.postprocessing_rules : null).toEqual(rules);
  expect(mcap?.source_format === "MCAP" ? mcap.configuration.postprocessing_rules : null).toEqual(rules);
  expect(bundle?.source_format === "CAPTURE_BUNDLE" ? bundle.configuration.postprocessing_rules : null).toEqual(rules);

  const explicitDoc = { ...normalized, input_mode: "EXPLICIT" as const };
  const explicitNormalized = normalizeAdapters(explicitDoc);
  const explicitLerobot = explicitNormalized.adapters.find((a) => a.source_format === "LEROBOT_V3");
  const explicitBundle = explicitNormalized.adapters.find((a) => a.source_format === "CAPTURE_BUNDLE");
  expect(explicitLerobot?.source_format === "LEROBOT_V3" ? explicitLerobot.postprocessing_rules : null).toEqual(rules);
  expect(explicitBundle?.source_format === "CAPTURE_BUNDLE" ? explicitBundle.configuration.postprocessing_rules : null).toEqual(rules);
});


it("unifies v2 postprocessing_rules from MCAP across EXPLICIT CAPTURE_BUNDLE and LEROBOT_V3 adapters", () => {
  const doc = fixtureDocument();
  doc.input_mode = "EXPLICIT";
  doc.output.algorithm = "capture-structure/v2";
  const rules = {
    version: 2 as const,
    rules: [
      { kind: "action_from_state" as const, enabled: true, axes: ["Joint1_L"], match: "at_or_after" as const },
    ],
  };
  doc.output.features["observation.state"] = {
    role: "state",
    dtype: "float64",
    shape: [2],
    names: ["Joint1_R", "Joint1_L"],
    units: ["rad", "rad"],
    required: true,
    missing: "presence_and_validity",
    validity_feature: null,
    media: {},
  };
  doc.output.features["action"] = {
    role: "action",
    dtype: "float64",
    shape: [2],
    names: ["Joint1_R", "Joint1_L"],
    units: ["rad", "rad"],
    required: true,
    missing: "presence_and_validity",
    validity_feature: null,
    media: {},
  };
  const cfg = {
    ...mcapConfiguration(doc),
    state_joint_names: ["Joint1_R", "Joint1_L"],
    state_joint_units: ["rad", "rad"],
    action_joint_names: ["Joint1_R", "Joint1_L"],
    action_joint_units: ["rad", "rad"],
  };
  doc.adapters = [
    {
      source_format: "MCAP",
      parser_version: "native-mcap-recording/3",
      configuration: { ...cfg, postprocessing_rules: rules },
    },
    {
      source_format: "CAPTURE_BUNDLE",
      parser_version: "capture-bundle/1",
      configuration: { ...cfg, postprocessing_rules: null },
    },
    {
      source_format: "LEROBOT_V3",
      parser_version: "lerobot-v3/1",
      codebase_version: "v3.0",
      feature_sources: {},
    },
  ];

  const normalized = normalizeAdapters(doc);
  const mcap = normalized.adapters.find((a) => a.source_format === "MCAP");
  const bundle = normalized.adapters.find((a) => a.source_format === "CAPTURE_BUNDLE");
  const lerobot = normalized.adapters.find((a) => a.source_format === "LEROBOT_V3");
  expect(mcap?.source_format === "MCAP" ? mcap.configuration.postprocessing_rules : null).toEqual(rules);
  expect(bundle?.source_format === "CAPTURE_BUNDLE" ? bundle.configuration.postprocessing_rules : null).toEqual(rules);
  expect(lerobot?.source_format === "LEROBOT_V3" ? lerobot.postprocessing_rules : null).toEqual(rules);
});
