import VisibilityOutlinedIcon from "@mui/icons-material/VisibilityOutlined";
import WorkspacesOutlinedIcon from "@mui/icons-material/WorkspacesOutlined";
import { useBuilderWorkingScope, useFactGroups, usePersonas } from "../../../api/hooks";
import { useT } from "../../../i18n";
import HeaderChoiceMenu from "./HeaderChoiceMenu";

/**
 * View as and Fact group are the Model Builder's shared working selection.
 * Each header icon opens its choices as a menu and closes on a choice.
 * Canvas, Query, KPIs and Analytics read the selection. View as lists every persona
 * (D15): modellers preview any persona; the model service still binds access,
 * the UI never filters objects itself. The fact group icon shows only when the
 * model has several fact groups, or a stored choice that must be cleared.
 */
export default function ViewAsPicker({ projectId, modelId }: { projectId: string; modelId: string }) {
  const t = useT();
  const working = useBuilderWorkingScope(projectId, modelId, [], false);
  const principalKey = working.scope.principalKey;
  const personas = usePersonas(projectId, modelId, { forAudience: false, principalKey });
  const groups = useFactGroups(projectId, modelId, principalKey);
  const groupList = groups.data ?? [];
  // A load failure also shows the icon, so the error stays visible.
  const showGroups = groups.isError || groupList.length > 1 || (!!working.factGroupId && !!groups.data);

  return (
    <>
      <HeaderChoiceMenu
        testId="persona-picker"
        icon={<VisibilityOutlinedIcon fontSize="small" />}
        label={t("viewAs.label")}
        activeLabel={(name) => t("viewAs.current", { choice: name })}
        automaticLabel={t("persona.automatic")}
        choices={personas.data ?? []}
        value={working.personaId}
        onChange={working.setPersonaId}
        pending={personas.isLoading}
        failed={personas.isError}
        disabled={!principalKey}
      />
      {showGroups && (
        <HeaderChoiceMenu
          testId="fact-group-picker"
          icon={<WorkspacesOutlinedIcon fontSize="small" />}
          label={t("persona.factGroupLabel")}
          activeLabel={(name) => t("viewAs.currentFactGroup", { choice: name })}
          automaticLabel={t("persona.automaticGroup")}
          choices={groupList}
          value={working.factGroupId}
          onChange={working.setFactGroupId}
          pending={groups.isLoading}
          failed={groups.isError}
          disabled={!principalKey}
        />
      )}
    </>
  );
}
