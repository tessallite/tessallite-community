import { useState, useCallback, useRef } from 'react';
import {
  Dialog, DialogTitle, DialogContent, DialogActions,
  Button, Typography, Box, Stepper, StepLabel, Step, ThemeProvider, TextField,
  Collapse,
} from '@mui/material';
import { WarningAmber, ContentCopy, ExpandMore, ExpandLess } from '@mui/icons-material';
import { tokens, theme } from '../../theme';
import { buildMsolapConnectionString, buildXmlaEndpointUrl, TESSALLITE_CONNECTION_NAME } from '../../utils/excelFormulas';
import {
  checkNativeConnection, nativeConnectionTarget, readNativeConnection, recordNativeConnection,
  withdrawNativeConnection, xmlaGatewayBase,
} from '../../utils/nativeConnection';
import { strings, templates } from '../../i18n/strings';

interface LiveConnectionWizardProps {
  open: boolean;
  onClose: () => void;
  serverUrl: string;
  catalog: string;
  scope?: Parameters<typeof buildXmlaEndpointUrl>[1];
}

// eslint-disable-next-line no-control-regex
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;

function validateXmlaUser(value: string): string | null {
  if (!value.trim()) return strings.liveConnection.xmlaUsernameRequired;
  if (CONTROL_CHAR_RE.test(value)) return strings.liveConnection.xmlaUsernameInvalid;
  return null;
}

export default function LiveConnectionWizard({
  open, onClose, serverUrl, catalog, scope,
}: LiveConnectionWizardProps) {
  const [step, setStep] = useState(0);
  const [xmlaUser, setXmlaUser] = useState('');
  const [touched, setTouched] = useState(false);
  // Bug-6727: the raw MSOLAP connection string is demoted to an advanced
  // expandable section so the primary flow uses the simpler Server-name path.
  const [advancedOpen, setAdvancedOpen] = useState(false);

  const xmlaUserError = touched ? validateXmlaUser(xmlaUser) : null;

  const gatewayBase = xmlaGatewayBase(serverUrl);
  const target = nativeConnectionTarget(serverUrl, catalog, scope);
  const xmlaEndpointUrl = target.endpoint;
  // What this workbook records as its "Tessallite" connection; the add-in
  // cannot read the connection itself, only the user's confirmation. The
  // confirmation is withdrawn before the setup steps are shown and counts
  // again only once the user confirms and the workbook has saved it.
  const [recordOutcome, setRecordOutcome] = useState<'idle' | 'saving' | 'saved' | 'failed'>('idle');
  const [withdrawOutcome, setWithdrawOutcome] = useState<'idle' | 'withdrawing' | 'failed'>('idle');
  const recordAttempt = useRef(0);
  const nativeCheck = open && (step === 0 || step === 2) ? checkNativeConnection(readNativeConnection(), target) : null;

  const connectionString = buildMsolapConnectionString(
    gatewayBase,
    catalog,
    xmlaUser || undefined,
    scope,
  );

  const clearCredentials = useCallback(() => {
    setXmlaUser('');
    setTouched(false);
  }, []);

  // F-025-18: Office.js exposes no `workbook.connections.add`, so automatic
  // creation never worked — the old code threw and silently fell through to
  // the manual step. Go straight to the manual setup instructions, the only
  // path that actually works.
  // Bug-5784: do NOT clear credentials here — the user's xmlaUser input from
  // step 0 is needed to build the connection string shown in step 1.
  // The setup steps change the workbook's one connection, so the previous
  // confirmation is withdrawn, and saved as withdrawn, before they are shown.
  const handleStartSetup = async () => {
    const attempt = ++recordAttempt.current;
    setRecordOutcome('idle');
    setWithdrawOutcome('withdrawing');
    const withdrawn = await withdrawNativeConnection();
    if (attempt !== recordAttempt.current) return;
    setWithdrawOutcome(withdrawn ? 'idle' : 'failed');
    if (withdrawn) setStep(1);
  };

  const handleConfirmSetup = async () => {
    const attempt = ++recordAttempt.current;
    setRecordOutcome('saving');
    const saved = await recordNativeConnection(target);
    if (attempt === recordAttempt.current) setRecordOutcome(saved ? 'saved' : 'failed');
  };

  const handleClose = useCallback(() => {
    recordAttempt.current += 1;
    setStep(0);
    setAdvancedOpen(false);
    setRecordOutcome('idle');
    setWithdrawOutcome('idle');
    clearCredentials();
    onClose();
  }, [onClose, clearCredentials]);

  const handleCopyServerUrl = useCallback(() => {
    navigator.clipboard.writeText(xmlaEndpointUrl).catch(() => {});
  }, [xmlaEndpointUrl]);

  const handleCopyConnectionString = useCallback(() => {
    navigator.clipboard.writeText(connectionString).catch(() => {});
  }, [connectionString]);

  return (
    <ThemeProvider theme={theme}>
    <Dialog open={open} onClose={handleClose} maxWidth={false} sx={{ '& .MuiDialog-paper': { width: 380, borderRadius: 2 } }}>
      <DialogTitle sx={{ fontSize: 14, fontWeight: 700 }}>
        {strings.liveConnection.title}
      </DialogTitle>

      <DialogContent sx={{ p: 2 }}>
        <Stepper activeStep={step} alternativeLabel sx={{ mb: 2 }}>
          <Step><StepLabel>{strings.liveConnection.stepStart}</StepLabel></Step>
          <Step><StepLabel>{strings.liveConnection.stepConnect}</StepLabel></Step>
          <Step><StepLabel>{strings.liveConnection.stepVerify}</StepLabel></Step>
        </Stepper>

        {step === 0 && (
          <Box>
            <Typography sx={{ fontSize: 13, mb: 1 }}>
              {strings.liveConnection.description}
            </Typography>
            <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, mb: 1 }}>
              {strings.liveConnection.note}
            </Typography>
            <TextField
              fullWidth
              size="small"
              label={strings.liveConnection.xmlaUsernameLabel}
              value={xmlaUser}
              onChange={e => setXmlaUser(e.target.value)}
              onBlur={() => setTouched(true)}
              error={!!xmlaUserError}
              helperText={xmlaUserError}
              sx={{ mb: 1 }}
            />
            <Typography sx={{ fontSize: 10, color: tokens.colorTextSecondary }}>
              {strings.liveConnection.credentialNote}
            </Typography>
            {nativeCheck?.kind === 'other_scope' && (
              <Typography role="alert" sx={{ fontSize: 11, fontWeight: 600, color: tokens.colorGoldDark, mt: 1 }}>
                {templates.liveConnection.otherScopeRecorded(nativeCheck.recorded.endpoint, nativeCheck.recorded.catalog)}
              </Typography>
            )}
            {nativeCheck?.kind === 'matches' && (
              <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, mt: 1 }}>
                {strings.liveConnection.connectionRecorded}
              </Typography>
            )}
            {nativeCheck && nativeCheck.kind !== 'not_recorded' && (
              <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, mt: 1 }}>
                {strings.liveConnection.continueWithdraws}
              </Typography>
            )}
          </Box>
        )}

        {step === 1 && (
          <Box>
            {/* Bug-6727: Server-name flow — the primary path that works in
                current Excel (desktop and web). The old "From Other Sources >
                Analysis Services" menu path no longer exists in the modern
                ribbon and the raw MSOLAP string cannot be pasted into the
                modern connection dialog. */}
            <Typography sx={{ fontSize: 13, fontWeight: 600, mb: 0.75 }}>
              {strings.liveConnection.serverFlowTitle}
            </Typography>
            <Box component="ol" sx={{ fontSize: 12, color: tokens.colorCharcoal, pl: 2.5, m: 0, mb: 1, '& li': { mb: 0.5 } }}>
              <li>{strings.liveConnection.serverStep1Prefix}<strong>{strings.liveConnection.serverStep1Bold}</strong></li>
              <li>{strings.liveConnection.serverStep2}</li>
              <li>
                {strings.liveConnection.serverStep3Prefix}
                <Box component="span" sx={{ fontFamily: tokens.fontMono, fontSize: 11, bgcolor: tokens.colorSubtleFill, px: 0.5, borderRadius: 0.5 }}>
                  {xmlaEndpointUrl}
                </Box>
                <Button
                  size="small"
                  variant="text"
                  startIcon={<ContentCopy sx={{ fontSize: 12 }} />}
                  onClick={handleCopyServerUrl}
                  sx={{ textTransform: 'none', fontSize: 10, ml: 0.5, minWidth: 'auto', py: 0 }}
                >
                  {strings.liveConnection.copy}
                </Button>
              </li>
              <li>{strings.liveConnection.serverStep4Prefix}<strong>{strings.liveConnection.serverStep4Bold}</strong></li>
              <li>{strings.liveConnection.serverStep5}</li>
            </Box>

            {/* Bug-6707: the friendly name is the binding contract for every
                CUBE formula this add-in inserts (F-025-10). Excel defaults it
                from the server/catalog, so without this step the user creates
                a connection the formulas can never resolve against. The name
                is the same for every model, persona and fact group: the scope
                travels in the server address, never in the name. */}
            <Typography sx={{ fontSize: 11, fontWeight: 600, color: tokens.colorGoldDark, mb: 1 }}>
              {templates.liveConnection.connectionNameInstruction(TESSALLITE_CONNECTION_NAME)}
            </Typography>

            {/* Bug-6727: raw connection string demoted to expandable advanced note */}
            <Box sx={{ borderTop: `1px solid ${tokens.colorBorderLight}`, pt: 0.75 }}>
              <Box
                component="button"
                onClick={() => setAdvancedOpen(!advancedOpen)}
                sx={{
                  display: 'flex', alignItems: 'center', gap: 0.5,
                  fontSize: 11, fontWeight: 600, color: tokens.colorTextSecondary,
                  bgcolor: 'transparent', border: 'none', cursor: 'pointer', p: 0,
                }}
              >
                {advancedOpen ? <ExpandLess sx={{ fontSize: 16 }} /> : <ExpandMore sx={{ fontSize: 16 }} />}
                {strings.liveConnection.advancedToggle}
              </Box>
              <Collapse in={advancedOpen}>
                <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, mt: 0.5, mb: 0.5 }}>
                  {strings.liveConnection.advancedNote}
                </Typography>
                <Box sx={{ bgcolor: tokens.colorSubtleFill, p: 1, borderRadius: 1, mb: 0.5 }}>
                  <Typography sx={{ fontSize: 10, fontFamily: tokens.fontMono, wordBreak: 'break-all' }}>
                    {connectionString}
                  </Typography>
                </Box>
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={<ContentCopy sx={{ fontSize: 12 }} />}
                  onClick={handleCopyConnectionString}
                  sx={{ textTransform: 'none', fontSize: 10 }}
                >
                  {strings.liveConnection.copyConnectionString}
                </Button>
              </Collapse>
            </Box>
          </Box>
        )}

        {step === 2 && (
          <Box>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1.5 }}>
              <WarningAmber sx={{ fontSize: 20, color: tokens.colorGoldDark }} />
              <Typography sx={{ fontSize: 13, fontWeight: 600, color: tokens.colorGoldDark }}>
                {strings.liveConnection.setupUnverified}
              </Typography>
            </Box>
            <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, mb: 1 }}>
              {strings.liveConnection.nativeConnectionScope}
            </Typography>
            <Typography sx={{ fontSize: 13, fontWeight: 600, mb: 0.5 }}>
              {strings.liveConnection.verifyTitle}
            </Typography>
            <Box component="ol" sx={{ fontSize: 12, color: tokens.colorCharcoal, pl: 2.5, m: 0, mb: 1.5, '& li': { mb: 0.5 } }}>
              <li>{templates.liveConnection.verifyConnection(TESSALLITE_CONNECTION_NAME, xmlaEndpointUrl, catalog)}</li>
              <li>{templates.liveConnection.verifyConfirm(strings.liveConnection.confirmSetup)}</li>
              <li>{strings.liveConnection.verifyKnownValue}</li>
              <li>{strings.liveConnection.verifyResult}</li>
              <li>{strings.liveConnection.verifyRefresh}</li>
            </Box>
            {nativeCheck?.kind === 'matches' && (
              <Typography sx={{ fontSize: 11, color: tokens.colorTextSecondary, mb: 1 }}>
                {strings.liveConnection.connectionRecorded}
              </Typography>
            )}
            {recordOutcome === 'failed' && (
              <Typography role="alert" sx={{ fontSize: 11, color: tokens.colorRed, mb: 1 }}>
                {strings.liveConnection.recordFailed}
              </Typography>
            )}
            <Typography sx={{ fontSize: 13, mb: 1 }}>
              {strings.liveConnection.pivotInstructions}
            </Typography>
            <Box component="ol" sx={{ fontSize: 12, color: tokens.colorCharcoal, pl: 2.5, m: 0, '& li': { mb: 0.5 } }}>
              <li>{strings.liveConnection.pivotStep1Prefix}<strong>{strings.liveConnection.pivotStep1Bold}</strong></li>
              <li>{strings.liveConnection.pivotStep2Prefix}<strong>{strings.liveConnection.pivotStep2Bold}</strong></li>
              <li>{strings.liveConnection.pivotStep3Prefix}<strong>{strings.liveConnection.pivotStep3Bold}</strong></li>
              <li>{strings.liveConnection.pivotStep4Prefix}<strong>{templates.liveConnection.quotedName(TESSALLITE_CONNECTION_NAME)}</strong>{strings.liveConnection.pivotStep4Suffix}</li>
              <li>{strings.liveConnection.pivotStep5}</li>
            </Box>
          </Box>
        )}
        {withdrawOutcome === 'failed' && (
          <Typography role="alert" sx={{ fontSize: 11, color: tokens.colorRed, mt: 1 }}>
            {strings.liveConnection.withdrawFailed}
          </Typography>
        )}
      </DialogContent>

      <DialogActions sx={{ px: 1, pb: 1.5, flexWrap: 'wrap' }}>
        <Button size="small" onClick={handleClose} sx={{ minWidth: 0, textTransform: 'none' }}>{strings.liveConnection.close}</Button>
        <Box sx={{ flex: 1 }} />
        {step > 0 && (
          <Button
            size="small"
            disabled={withdrawOutcome === 'withdrawing'}
            onClick={() => { if (step === 2) void handleStartSetup(); else setStep(step - 1); }}
            sx={{ textTransform: 'none' }}
          >
            {strings.liveConnection.back}
          </Button>
        )}
        {step === 0 && (
          <Button
            size="small"
            variant="contained"
            disabled={!catalog || !!validateXmlaUser(xmlaUser) || withdrawOutcome === 'withdrawing'}
            onClick={() => { setTouched(true); if (catalog && !validateXmlaUser(xmlaUser)) void handleStartSetup(); }}
            sx={{ textTransform: 'none' }}
          >
            {strings.liveConnection.next}
          </Button>
        )}
        {step === 1 && (
          <Button size="small" variant="contained" onClick={() => setStep(2)} sx={{ textTransform: 'none' }}>
            {strings.liveConnection.next}
          </Button>
        )}
        {step === 2 && (
          <Button
            size="small"
            variant="contained"
            disabled={!catalog || recordOutcome === 'saving' || withdrawOutcome === 'withdrawing' || nativeCheck?.kind === 'matches'}
            onClick={() => { void handleConfirmSetup(); }}
            sx={{ textTransform: 'none' }}
          >
            {strings.liveConnection.confirmSetup}
          </Button>
        )}
      </DialogActions>
    </Dialog>
    </ThemeProvider>
  );
}
