"""Training features for the HC recorder contract."""
import json
from .capture_plan import LEROBOT_GENERATED_FEATURES


def features_for(manifest):
    joint_names = {'observation.state': manifest['joint_names'],
                   'action': manifest.get('action_joint_names', manifest['joint_names'])}
    features = {key: {'dtype': 'float32', 'shape': (len(names),), 'names': names}
                for key, names in joint_names.items()}
    for key in joint_names:
        if key in manifest.get('joint_units', {}):
            features[key]['units'] = manifest['joint_units'][key]
        if manifest.get('binary_hand_sources'):
            groups = manifest.get('binary_hand_groups')
            if groups is None:
                groups = [name.removesuffix('_grip')+'_hand' for name in manifest['binary_hand_sources'][key]]
            features[key]['hc.hand_semantics'] = {group: 'binary_grasp' for group in groups}
        if manifest.get('grip_contract_version'):
            features[key]['hc.grip_contract_version'] = manifest['grip_contract_version']
            if key == 'observation.state':
                features[key]['hc.grip_state_semantics'] = 'previous_command_target'
    shared_training = 'live_camera_keys' in manifest
    for key, names in manifest.get('numeric_names', {}).items():
        features[key] = {'dtype': 'float32', 'shape': (len(names),), 'names': names}
    for key, shape in manifest['dimensions'].items():
        features[key] = {'dtype': 'video', 'shape': tuple(shape), 'names': ['height', 'width', 'channels']}
    if not shared_training:
        features['observation.source_time'] = {'dtype': 'float64', 'shape': (len(manifest['source_keys']),), 'names': manifest['source_keys']}
        features['observation.recording_time'] = {'dtype': 'float64', 'shape': (1,), 'names': ['seconds_since_first_log_time']}
    if manifest.get('correction') or manifest.get('session'):
        features['intervention'] = {'dtype': 'bool', 'shape': (1,), 'names': ['human_action']}
    if manifest.get('correction') or manifest.get('action_axis_validity'):
        features['action.valid'] = {'dtype': 'bool', 'shape': (len(joint_names['action']),), 'names': joint_names['action']}
    if manifest.get('state_axis_validity'):
        features['observation.state_valid'] = {
            'dtype': 'bool', 'shape': (len(joint_names['observation.state']),), 'names': joint_names['observation.state']}
    live_fields = {}
    if manifest.get('binary_hand_sources') or manifest.get('hc_motion_capture_contract'):
        live_fields = {'observation.state_time_ns': joint_names['observation.state'], 'action.source_time_ns': joint_names['action']}
    if 'live_camera_keys' in manifest:
        live_fields = {'observation.timestamp_ns': ['ros_epoch'],
                       'observation.source_timestamp_ns': manifest.get('live_source_keys', manifest['source_keys']),
                       'observation.state_time_ns': joint_names['observation.state'],
                       'action.source_time_ns': joint_names['action']}
        if manifest['live_camera_keys']:
            camera_names = manifest['live_camera_keys']
            live_fields['observation.camera_time_ns'] = camera_names
            live_fields['observation.camera_valid'] = camera_names
    for field, axes in live_fields.items():
        dtype = 'bool' if field == 'observation.camera_valid' else 'int64'
        features[field] = {'dtype': dtype, 'shape': (len(axes),), 'names': axes}
    if not shared_training and 'sync_audit' in manifest:
        for field in ('source_available', 'source_valid', 'source_age'):
            features['observation.' + field] = {'dtype': 'float32', 'shape': (len(manifest['source_keys']),), 'names': manifest['source_keys']}
    if manifest.get('capture_snapshot'):
        from .capture_plan import validate_lerobot_info
        snapshot = manifest['capture_snapshot']
        for name, declaration in snapshot['output']['features'].items():
            source = snapshot['effective_adapter']['feature_sources'].get(name, name)
            if source in features and features[source]['dtype'] in ('float32', 'float64'):
                # JointState contains float64. Preserve it when the shared MCAP/LeRobot
                # contract explicitly requires that precision.
                if declaration['dtype'] in ('float32', 'float64'):
                    features[source]['dtype'] = declaration['dtype']
                if declaration.get('units'):
                    features[source]['units'] = declaration['units']
        validate_lerobot_info(manifest['capture_snapshot'], {'fps': manifest['fps'], 'codebase_version': 'v3.0',
            'features': {**LEROBOT_GENERATED_FEATURES, **json.loads(json.dumps(features))}})
    return json.loads(json.dumps({**features, **LEROBOT_GENERATED_FEATURES}))
