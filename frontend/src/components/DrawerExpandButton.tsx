import { DrawerExpandButton as SharedDrawerExpandButton } from "@tessallite/shared-ui";
import { useT } from "../i18n";

// The product's drawers and the shared chat trace drawer use one expand /
// retract control (shared-ui); this binds it to the web application's strings.
export default function DrawerExpandButton({
  expanded,
  onToggle,
}: {
  expanded: boolean;
  onToggle: () => void;
}) {
  const t = useT();
  return (
    <SharedDrawerExpandButton
      expanded={expanded}
      onToggle={onToggle}
      expandLabel={t("drawer.expandPanel")}
      retractLabel={t("drawer.retractPanel")}
    />
  );
}
