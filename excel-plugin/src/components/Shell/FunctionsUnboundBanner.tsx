import { Box, Typography } from '@mui/material';
import { tokens } from '../../theme';
import { strings } from '../../i18n/strings';

/**
 * Bug-10155: the custom-functions runtime did not acknowledge a formula the
 * pane just wrote, so its cells will read #NAME?. The pane is the only surface
 * that can say so — the functions runtime cannot show UI — and the message
 * names the recovery the user has to perform.
 */
export default function FunctionsUnboundBanner() {
  return (
    <Box
      role="alert"
      data-testid="functions-unbound-banner"
      sx={{
        px: '10px', py: '4px', flexShrink: 0, bgcolor: tokens.colorRedBg,
        display: 'flex', alignItems: 'center',
      }}
    >
      <Typography sx={{ fontSize: 11, color: tokens.colorRed, overflowWrap: 'anywhere' }}>
        {strings.connection.functionsUnbound}
      </Typography>
    </Box>
  );
}
