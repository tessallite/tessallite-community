import { Box, Typography } from "@mui/material";
import { useT } from "../../i18n";

export default function DemoTenantPanel() {
  const t = useT();

  return (
    <Box sx={{ p: 2, maxWidth: 560 }}>
      <Typography variant="h6" sx={{ mb: 2 }}>
        {t("demoTenant.title")}
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3 }}>
        {t("demoTenant.workspaceDescription")}
      </Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 4 }}>
        {t("demoTenant.signInInstructions")}
      </Typography>
    </Box>
  );
}
