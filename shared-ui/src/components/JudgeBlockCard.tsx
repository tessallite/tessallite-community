import { Button } from "@mui/material";
import { Replay } from "@mui/icons-material";
import { useChatContext } from "../providers/ChatProvider";

interface JudgeBlockCardProps {
  onResend?: (prompt: string) => void;
  disabled?: boolean;
}

export function JudgeBlockCard({
  onResend,
  disabled = false,
}: JudgeBlockCardProps) {
  const { t } = useChatContext();

  const handleResend = () => {
    onResend?.(t("judge.correctPreviousNoReason"));
  };

  if (!onResend) return null;
  return (
    <Button
      size="small"
      variant="outlined"
      startIcon={<Replay fontSize="small" />}
      disabled={disabled}
      onClick={handleResend}
      sx={{ mt: 1, fontSize: 11, py: 0.25, px: 1 }}
    >
      {t("judge.requestCorrection")}
    </Button>
  );
}
