import { Box, Typography } from "@mui/material";
import { useT } from "../../../i18n";

export default function ConnectBIStep() {
  const t = useT();

  return (
    <Box>
      <Typography variant="h6" gutterBottom>
        {t("wizardConnectBI.title")}
      </Typography>
      <Typography variant="body1" paragraph>
        {t("wizardConnectBI.endpoints")}
      </Typography>
    </Box>
  );
}
