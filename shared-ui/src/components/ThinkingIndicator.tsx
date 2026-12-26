import { useEffect, useState } from "react";
import { Box, Typography, useMediaQuery } from "@mui/material";
import { useChatContext } from "../providers/ChatProvider";

const thinkingIcon = new URL("../animated-icon/tessallite_thinking_continuous.gif", import.meta.url).href;
const stillIcon = new URL("../animated-icon/tessallite icon.png", import.meta.url).href;
const thinkingTexts = [
  new URL("../animated-icon/agent_thinking.gif", import.meta.url).href,
  new URL("../animated-icon/getting_data.gif", import.meta.url).href,
  new URL("../animated-icon/tessalliting.gif", import.meta.url).href,
];

export function ThinkingIndicator({
  compact = false,
  stalled = false,
}: {
  compact?: boolean;
  stalled?: boolean;
}) {
  const { t } = useChatContext();
  const reducedMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const [textIndex, setTextIndex] = useState(0);

  useEffect(() => {
    if (reducedMotion) return;
    const interval = setInterval(() => {
      setTextIndex((index) => (index + 1) % thinkingTexts.length);
    }, 3000);
    return () => clearInterval(interval);
  }, [reducedMotion]);

  return (
    <Box
      role="status"
      aria-label={stalled ? t("chat.stillWorking") : t("chat.thinkingAria")}
      sx={{ fontSize: compact ? 12 : 13, lineHeight: 1.4, color: "text.secondary" }}
    >
      <Box
        aria-hidden="true"
        sx={(theme) => ({
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          width: "fit-content",
          ...(theme.palette.mode === "dark"
            ? { bgcolor: "grey.100", color: "grey.900", borderRadius: 0.5, px: 0.5 }
            : {}),
        })}
      >
        {/* Both assets have transparent padding; this keeps their visible ink text-sized. */}
        <Box
          component="img"
          src={reducedMotion ? stillIcon : thinkingIcon}
          alt=""
          sx={{ display: "block", height: "1.75em", width: "1.75em", flexShrink: 0 }}
        />
        {reducedMotion ? (
          <Box component="span">{t("chat.thinking")}</Box>
        ) : (
          <Box
            component="img"
            src={thinkingTexts[textIndex]}
            alt=""
            sx={{ display: "block", height: "1.75em", width: "auto" }}
          />
        )}
      </Box>
      {stalled && (
        <Typography component="div" sx={{ mt: 0.5, fontSize: compact ? 11 : 12 }}>
          {t("chat.stillWorking")}
        </Typography>
      )}
    </Box>
  );
}
