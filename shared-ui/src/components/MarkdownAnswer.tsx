import React, { useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Box } from "@mui/material";

interface MarkdownAnswerProps {
  content: string;
  compact?: boolean;
}

export function MarkdownAnswer({ content, compact = false }: MarkdownAnswerProps) {
  const components = useMemo(
    () => ({
      img: ({ alt }: React.ImgHTMLAttributes<HTMLImageElement>) => alt ?? null,
      a: ({
        href,
        children,
        ...props
      }: React.AnchorHTMLAttributes<HTMLAnchorElement> & {
        children?: React.ReactNode;
      }) => (
        <a href={href} target="_blank" rel="noopener noreferrer" {...props}>
          {children}
        </a>
      ),
      table: ({
        children,
        ...props
      }: React.HTMLAttributes<HTMLTableElement> & {
        children?: React.ReactNode;
      }) => (
        <Box sx={{ overflowX: "auto", my: 1 }}>
          <table {...props}>{children}</table>
        </Box>
      ),
      pre: ({
        children,
        ...props
      }: React.HTMLAttributes<HTMLPreElement> & {
        children?: React.ReactNode;
      }) => (
        <Box
          component="pre"
          sx={{
            bgcolor: "action.hover",
            p: 1.5,
            borderRadius: 1,
            overflowX: "auto",
            maxWidth: "100%",
            fontSize: 13,
            fontFamily:
              '"JetBrains Mono", "SFMono-Regular", "Consolas", monospace',
          }}
          {...props}
        >
          {children}
        </Box>
      ),
      code: ({
        className,
        children,
        ...props
      }: React.HTMLAttributes<HTMLElement> & {
        children?: React.ReactNode;
      }) => {
        const isBlock = className?.includes("language-");
        if (isBlock) {
          return (
            <code className={className} {...props}>
              {children}
            </code>
          );
        }
        return (
          <Box
            component="code"
            sx={{
              bgcolor: "action.hover",
              px: 0.5,
              py: 0.15,
              borderRadius: 0.5,
              fontSize: 13,
              fontFamily:
                '"JetBrains Mono", "SFMono-Regular", "Consolas", monospace',
            }}
            {...props}
          >
            {children}
          </Box>
        );
      },
    }),
    [],
  );

  return (
    <Box
      sx={{
        ...(compact ? { px: 1, py: 0.5 } : {}),
        fontSize: compact ? 12 : 15,
        lineHeight: compact ? 1.4 : 1.6,
        minWidth: 0,
        maxWidth: "100%",
        overflowWrap: "anywhere",
        wordBreak: "break-word",
        "& h1, & h2, & h3, & h4, & h5, & h6": { mt: compact ? 0.75 : 1.5, mb: 0.5 },
        "& p": { my: 0.5 },
        "& ul, & ol": { my: 0.5, pl: 2 },
        "& li": { my: 0.25 },
        "& blockquote": {
          borderLeft: 3,
          borderColor: "divider",
          pl: 2,
          my: 1,
          color: "text.secondary",
        },
        "& hr": { borderColor: "divider", my: 2 },
        "& table": {
          borderCollapse: "collapse",
          width: "100%",
          fontSize: 13,
        },
        "& th, & td": {
          border: 1,
          borderColor: "divider",
          px: 1,
          py: 0.5,
          textAlign: "left",
        },
        "& th": { bgcolor: "action.hover", fontWeight: 600 },
      }}
    >
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={components}
      >
        {content}
      </ReactMarkdown>
    </Box>
  );
}
