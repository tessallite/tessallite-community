import { useCallback, useContext, useRef } from "react";
import { Box } from "@mui/material";
import type { ImpactAcknowledgement } from "../../api/types_domains/model_impact";
import { useT } from "../../i18n";
import { deleteImpactsToConfirm } from "../../utils/impactAcknowledgement";
import { ConfirmContext } from "./useConfirm";

/** A delete request can carry the analyses the modeller confirmed. */
export type GuardedDelete = (options?: ImpactAcknowledgement) => Promise<unknown>;

/**
 * Send a delete the service may guard.
 *
 * When the service answers that the delete affects other objects and waits for
 * a confirmation, the impact it reported is shown in the confirm dialog, and on
 * confirmation the request is repeated with the confirmation. Resolves true
 * when the delete was done and false when the modeller did not confirm. Any
 * other answer is thrown unchanged.
 */
export function useImpactConfirmedDelete(): (send: GuardedDelete) => Promise<boolean> {
  // The returned function keeps one identity (the history engine holds it in
  // its callbacks); it reads the current dialog and translator when it runs.
  const confirm = useContext(ConfirmContext);
  const t = useT();
  const current = useRef({ confirm, t });
  current.current = { confirm, t };
  return useCallback(
    async (send: GuardedDelete) => {
      const { confirm, t } = current.current;
      let acknowledgement: ImpactAcknowledgement | undefined;
      for (;;) {
        try {
          await (acknowledgement ? send(acknowledgement) : send());
          return true;
        } catch (err) {
          const impacts = deleteImpactsToConfirm(err);
          // Without a dialog to ask in, the service's answer stays an error.
          if (impacts === null || confirm === null) throw err;
          const reportIds = impacts.map((impact) => impact.analysisId);
          if (reportIds.every((id) => acknowledgement?.impactAnalysisIds.includes(id))) throw err;
          const typeLabel = (type: string) => {
            const key = `impactGuard.objectType.${type}`;
            const label = t(key);
            return label === key ? type : label;
          };
          const confirmed = await confirm({
            title: t("impactGuard.deleteConfirmTitle"),
            message: t("impactGuard.acknowledgementRequired"),
            consequences: (
              <Box data-testid="delete-impact-summary">
                {impacts.map((impact, index) => (
                  <Box key={index} sx={{ mb: 1 }}>
                    {impact.targetName ? <Box component="strong">{impact.targetName}</Box> : null}
                    <Box component="ul" sx={{ m: 0, pl: 2 }}>
                      <li>{t("impactGuard.deleteChanged", { count: impact.changed })}</li>
                      {impact.removed > 0 ? (
                        <li>{t("impactGuard.deleteRemoved", { count: impact.removed })}</li>
                      ) : null}
                      {Object.entries(impact.byObjectType)
                        .sort(([a], [b]) => a.localeCompare(b))
                        .map(([type, count]) => (
                          <li key={type}>
                            {t("impactGuard.deleteAffectedOfType", { type: typeLabel(type), count })}
                          </li>
                        ))}
                    </Box>
                  </Box>
                ))}
              </Box>
            ),
            confirmLabel: t("impactGuard.deleteConfirmButton"),
          });
          if (!confirmed) return false;
          acknowledgement = { impactAnalysisIds: reportIds };
        }
      }
    },
    [],
  );
}
