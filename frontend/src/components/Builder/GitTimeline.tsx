import { useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { isAxiosError } from "axios";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Typography,
} from "@mui/material";
import { useT } from "../../i18n";
import { formatDateTime } from "../../i18n/dates";
import { versionsApi, type GitCommitEntry } from "../../api/versionsApi";

type Props = {
  projectId: string;
  modelId: string;
};

const PAGE_SIZE = 50;

const NODE_RADIUS = { layout: 5, model: 8, restore: 8 } as const;

function commitColor(type: string): string {
  if (type === "layout") return "#90a4ae";
  if (type === "restore") return "#ff9800";
  return "#1976d2";
}

function CommitNode({
  entry,
  previous,
  onViewDiff,
  t,
}: {
  entry: GitCommitEntry;
  previous: GitCommitEntry | undefined;
  onViewDiff: (sha1: string, sha2: string) => void;
  t: (key: string, vars?: Record<string, string>) => string;
}) {
  const r = NODE_RADIUS[entry.type as keyof typeof NODE_RADIUS] ?? 6;
  const color = commitColor(entry.type);
  const hasDeployTag = entry.tags.some((tag) => tag.startsWith("deploy/"));

  let label: string;
  if (entry.type === "layout") {
    label = t("versions.timelineLayoutCommit");
  } else if (entry.type === "restore" && entry.version != null) {
    label = t("versions.timelineRestoreCommit", {
      n: String(entry.version),
    });
  } else if (entry.version != null) {
    label = `v${entry.version}`;
  } else {
    label = t("versions.timelineModelCommit");
  }

  return (
    <Box sx={{ display: "flex", minHeight: 48 }}>
      {/* Timeline column */}
      <Box
        sx={{
          width: 32,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          flexShrink: 0,
        }}
      >
        <svg width={20} height={r * 2 + 4} style={{ flexShrink: 0 }}>
          <circle
            cx={10}
            cy={r + 2}
            r={r}
            fill={color}
            stroke={color}
            strokeWidth={1.5}
          />
        </svg>
        {previous && (
          <Box
            sx={{
              width: 2,
              flex: 1,
              backgroundColor: "divider",
              minHeight: 16,
            }}
          />
        )}
      </Box>

      {/* Content column */}
      <Box sx={{ flex: 1, pb: 1, pl: 1 }}>
        <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {label}
          </Typography>
          {hasDeployTag && (
            <Chip
              label={t("versions.timelineDeployTag")}
              color="success"
              size="small"
              sx={{ height: 20, fontSize: "0.7rem" }}
            />
          )}
        </Box>
        {entry.message && (
          <Typography variant="body2" color="text.secondary" noWrap>
            {entry.message}
          </Typography>
        )}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            mt: 0.25,
          }}
        >
          <Typography variant="caption" color="text.disabled">
            {formatDateTime(entry.timestamp)}
          </Typography>
          <Typography variant="caption" color="text.disabled">
            {entry.author}
          </Typography>
          {previous && (
            <Button size="small" sx={{ ml: "auto" }} onClick={() => onViewDiff(previous.sha, entry.sha)}>
              {t("versions.timelineViewDiff")}
            </Button>
          )}
        </Box>
      </Box>
    </Box>
  );
}

export default function GitTimeline({ projectId, modelId }: Props) {
  const t = useT();
  const [diffSha, setDiffSha] = useState<{ sha1: string; sha2: string } | null>(null);

  const commitsQuery = useInfiniteQuery({
    queryKey: ["git-log", projectId, modelId],
    queryFn: ({ pageParam }) => versionsApi.gitLog(projectId, modelId, PAGE_SIZE, pageParam),
    initialPageParam: 0,
    getNextPageParam: (page, _pages, offset) =>
      page.length === PAGE_SIZE ? offset + page.length : undefined,
    retry: false,
  });

  const diffQuery = useQuery({
    queryKey: ["git-diff", projectId, modelId, diffSha?.sha1, diffSha?.sha2],
    queryFn: () =>
      versionsApi.gitDiff(projectId, modelId, diffSha!.sha1, diffSha!.sha2),
    enabled: !!diffSha,
    retry: false,
  });

  if (commitsQuery.isError && !commitsQuery.isFetchNextPageError) {
    const error = commitsQuery.error;
    if (isAxiosError(error) && error.response?.status === 409) {
      return <Alert severity="info">{t("versions.timelineNotConfigured")}</Alert>;
    }
    return (
      <Alert severity="error" action={<Button onClick={() => commitsQuery.refetch()}>{t("common.retry")}</Button>}>
        {t("versions.timelineLoadFailed")}
      </Alert>
    );
  }

  if (commitsQuery.isLoading) {
    return (
      <Box sx={{ p: 4, textAlign: "center" }}>
        <CircularProgress size={24} />
      </Box>
    );
  }

  const commitsBySha = new Map<string, GitCommitEntry>();
  for (const entry of commitsQuery.data?.pages.flat() ?? []) {
    if (!commitsBySha.has(entry.sha)) commitsBySha.set(entry.sha, entry);
  }
  const commits = Array.from(commitsBySha.values());

  if (commits.length === 0) {
    return (
      <Typography color="text.secondary" sx={{ py: 4, textAlign: "center" }}>
        {t("versions.timelineEmpty")}
      </Typography>
    );
  }

  return (
    <>
      <Box sx={{ py: 1 }}>
        {commits.map((entry, i) => (
          <CommitNode
            key={entry.sha}
            entry={entry}
            previous={commits[i + 1]}
            onViewDiff={(sha1, sha2) => setDiffSha({ sha1, sha2 })}
            t={t}
          />
        ))}
        {commitsQuery.isFetchNextPageError && (
          <Alert
            severity="error"
            action={
              <Button disabled={commitsQuery.isFetching} onClick={() => commitsQuery.fetchNextPage()}>
                {t("common.retry")}
              </Button>
            }
          >
            {t("versions.timelineLoadFailed")}
          </Alert>
        )}
        {commitsQuery.hasNextPage && !commitsQuery.isFetchNextPageError && (
          <Box sx={{ textAlign: "center", py: 1 }}>
            <Button
              size="small"
              disabled={commitsQuery.isFetching}
              onClick={() => commitsQuery.fetchNextPage()}
            >
              {t("versions.timelineLoadMore")}
            </Button>
          </Box>
        )}
      </Box>

      {/* Diff modal */}
      <Dialog
        open={!!diffSha}
        onClose={() => setDiffSha(null)}
        maxWidth="md"
        fullWidth
      >
        <DialogTitle>{t("versions.timelineViewDiff")}</DialogTitle>
        <DialogContent>
          {diffQuery.isLoading && (
            <Box sx={{ p: 4, textAlign: "center" }}>
              <CircularProgress size={24} />
            </Box>
          )}
          {diffQuery.isError && (
            <Alert severity="error" action={<Button onClick={() => diffQuery.refetch()}>{t("common.retry")}</Button>}>
              {t("versions.timelineDiffFailed")}
            </Alert>
          )}
          {diffQuery.isSuccess && (
            <Box
              component="pre"
              sx={{
                fontFamily: "monospace",
                fontSize: "0.8rem",
                whiteSpace: "pre-wrap",
                wordBreak: "break-all",
                overflow: "auto",
                maxHeight: 500,
                p: 2,
                bgcolor: "grey.50",
                borderRadius: 1,
              }}
            >
              {diffQuery.data || t("versionDiff.noDifferences")}
            </Box>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDiffSha(null)}>{t("versions.close")}</Button>
        </DialogActions>
      </Dialog>
    </>
  );
}
