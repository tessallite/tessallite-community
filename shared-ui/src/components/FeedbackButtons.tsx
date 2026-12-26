import { useState } from "react";
import { IconButton, Stack, Typography } from "@mui/material";
import {
  ThumbUpAltOutlined,
  ThumbDownAltOutlined,
} from "@mui/icons-material";
import { useChatContext } from "../providers/ChatProvider";

interface FeedbackButtonsProps {
  onFeedback: (vote: "up" | "down") => void;
  compact?: boolean;
  vote?: string;
}

export function FeedbackButtons({ onFeedback, vote, compact = false }: FeedbackButtonsProps) {
  const { t } = useChatContext();
  const [pending, setPending] = useState(false);
  const [failed, setFailed] = useState(false);

  async function submit(next: "up" | "down") {
    setPending(true);
    setFailed(false);
    try {
      await onFeedback(next);
    } catch {
      setFailed(true);
    } finally {
      setPending(false);
    }
  }

  return (
    <Stack direction="row" spacing={0.25} alignItems="center">
      <IconButton
        size="small"
        onClick={() => void submit("up")}
        disabled={pending}
        aria-pressed={vote === "up"}
        color={vote === "up" ? "primary" : "default"}
        aria-label={t("feedback.helpful")}
        title={t("feedback.helpful")}
        sx={compact ? { width: 24, height: 24, p: 0 } : undefined}
      >
        <ThumbUpAltOutlined sx={{ fontSize: 14 }} />
      </IconButton>
      <IconButton
        size="small"
        onClick={() => void submit("down")}
        disabled={pending}
        aria-pressed={vote === "down"}
        color={vote === "down" ? "primary" : "default"}
        aria-label={t("feedback.notHelpful")}
        title={t("feedback.notHelpful")}
        sx={compact ? { width: 24, height: 24, p: 0 } : undefined}
      >
        <ThumbDownAltOutlined sx={{ fontSize: 14 }} />
      </IconButton>
      {failed && <Typography role="alert" variant="caption" color="error">
        {t("feedback.saveFailed")}
      </Typography>}
    </Stack>
  );
}
