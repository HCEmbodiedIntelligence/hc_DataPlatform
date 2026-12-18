import { useRef, useState } from "react";
import type { useIngestScope } from "../../../features/ingest/use-ingest-scope";
import {
  useDataSourceMutation,
} from "../../../features/ingest/api";
import {
  toWritableBindingWire,
  toWritableConnectorWire,
  type WritableConnectorBinding,
} from "../../../features/ingest/connectors/registry";
import { createMutationIntentKey } from "../../../features/ingest/mutation-machine";
import { getRobotBootstrap } from "../../../features/robots/api/client";
import {
  useScopedCreateRobot,
} from "../../../features/robots/api/hooks";
import { useScopedBindRobotModelVersion } from "../../../features/robot-models/api/hooks";
import type {
  RobotProvisioningPhase,
  SourceDraft,
} from "../components/SourceEditorDialog";
import {
  provisioningErrorMessage,
  type ProvisionedRobotAttempt,
} from "../external-helpers";
import type { DataSourcesSearch } from "../query-codec";

export function useCreateExternalSource({
  scope,
  applySearch,
  createMutation,
  createRobotMutation,
  bindRobotModelMutation,
}: {
  scope: ReturnType<typeof useIngestScope>;
  applySearch: (changes: Partial<DataSourcesSearch>) => void;
  createMutation: ReturnType<typeof useDataSourceMutation>;
  createRobotMutation: ReturnType<typeof useScopedCreateRobot>;
  bindRobotModelMutation: ReturnType<typeof useScopedBindRobotModelVersion>;
}) {
  const [createFlowPending, setCreateFlowPending] = useState(false);
  const [createFlowPhase, setCreateFlowPhase] =
    useState<RobotProvisioningPhase>("idle");
  const [createFlowError, setCreateFlowError] = useState<string | null>(null);
  const provisionedRobot = useRef<ProvisionedRobotAttempt | null>(null);

  const createSource = async (sourceDraft: SourceDraft) => {
    if (!scope) return;
    setCreateFlowPending(true);
    setCreateFlowError(null);
    let phase: RobotProvisioningPhase = "source";
    let robotId: string | null = null;
    try {
      if (
        sourceDraft.configuration.kind === "ROBOT" &&
        sourceDraft.robotProvisioning
      ) {
        phase = "instance";
        setCreateFlowPhase(phase);
        const provisioning = sourceDraft.robotProvisioning;
        if (provisioning.mode === "CREATE") {
          const signature = JSON.stringify({
            displayName: provisioning.displayName,
            serialNo: provisioning.serialNo,
            modelVersionId: provisioning.modelVersionId,
          });
          let attempt = provisionedRobot.current;
          if (!attempt || attempt.signature !== signature) {
            const robot = await createRobotMutation.mutateAsync({
              displayName: provisioning.displayName,
              serialNo: provisioning.serialNo,
              lifecycleStatus: "ACTIVE",
              connectivityState: "OFFLINE",
              connectivitySource: "data-source-provisioning",
              connectivityReasonCode: "AWAITING_DEVICE_BINDING",
              idempotencyKey: createMutationIntentKey(),
            });
            attempt = {
              signature,
              robotId: robot.id,
              robotEtag: robot.etag,
              boundModelVersionId:
                robot.effectiveModelBinding?.robotModelVersionId ?? null,
            };
            provisionedRobot.current = attempt;
          }
          robotId = attempt.robotId;
          if (attempt.boundModelVersionId !== provisioning.modelVersionId) {
            phase = "model";
            setCreateFlowPhase(phase);
            await bindRobotModelMutation.mutateAsync({
              versionId: provisioning.modelVersionId,
              robotId: attempt.robotId,
              robotEtag: attempt.robotEtag,
              idempotencyKey: createMutationIntentKey(),
            });
            provisionedRobot.current = {
              ...attempt,
              boundModelVersionId: provisioning.modelVersionId,
            };
          }
        } else {
          robotId = provisioning.robotId;
          if (provisioning.modelVersionId) {
            const robot = await getRobotBootstrap(
              scope.organizationId,
              provisioning.robotId,
            );
            if (
              robot.effectiveModelBinding?.robotModelVersionId !==
              provisioning.modelVersionId
            ) {
              phase = "model";
              setCreateFlowPhase(phase);
              await bindRobotModelMutation.mutateAsync({
                versionId: provisioning.modelVersionId,
                robotId: provisioning.robotId,
                robotEtag: robot.etag,
                idempotencyKey: createMutationIntentKey(),
              });
            }
          }
        }
      }

      phase = "source";
      setCreateFlowPhase(phase);
      const binding =
        sourceDraft.configuration.kind === "ROBOT" && robotId
          ? ({ kind: "ROBOT", robotId } satisfies WritableConnectorBinding)
          : sourceDraft.binding;
      const source = await createMutation.mutateAsync({
        scope,
        idempotencyKey: createMutationIntentKey(),
        body: {
          name: sourceDraft.name,
          source_type: sourceDraft.configuration.kind,
          source_format: sourceDraft.sourceFormat,
          source_format_version: sourceDraft.sourceFormatVersion,
          binding: toWritableBindingWire(binding),
          configuration: toWritableConnectorWire(sourceDraft.configuration),
          upload_policy_code: sourceDraft.uploadPolicyCode,
          ...(sourceDraft.credentialToken
            ? {
                credential_input: {
                  kind: "TOKEN",
                  token: sourceDraft.credentialToken,
                },
              }
            : {}),
        },
      });
      provisionedRobot.current = null;
      setCreateFlowPhase("idle");
      applySearch({ intent: undefined, sourceId: source.id });
    } catch (error) {
      setCreateFlowError(
        provisioningErrorMessage(error, phase, robotId ?? undefined),
      );
    } finally {
      setCreateFlowPending(false);
    }
  };


  const resetCreateFlow = () => {
    createMutation.reset();
    createRobotMutation.reset();
    bindRobotModelMutation.reset();
    setCreateFlowError(null);
    setCreateFlowPhase("idle");
  };

  return {
    createFlowPending,
    createFlowPhase,
    createFlowError,
    createSource,
    resetCreateFlow,
  };
}
