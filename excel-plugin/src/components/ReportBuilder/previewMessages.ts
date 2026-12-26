import { ApiError, formatApiError } from '../../api/client';
import { strings } from '../../i18n/strings';
import { classifyFailure, previewReason } from '../../utils/serviceFailure';

export function previewErrorMessage(error: unknown): string {
  if (!(error instanceof ApiError)) return strings.namedSetLibrary.previewFailed;
  const reason = classifyFailure(error.status, error.body);
  return reason === 'missing'
    ? strings.namedSetLibrary.previewMissing
    : formatApiError(error);
}

export function previewWarnings(warnings: string[]): string[] {
  const messages = warnings.map(warning => {
    switch (previewReason(warning)) {
      case 'busy': return strings.errors.busy;
      case 'advanced': return strings.namedSetLibrary.previewAdvanced;
      case 'denied': return strings.namedSetLibrary.previewDenied;
      case 'missing': return strings.namedSetLibrary.previewMissing;
      case 'forbidden': return strings.errors.denied;
      case 'failed': return strings.namedSetLibrary.previewEvaluationFailed;
      case 'truncated': return strings.namedSetLibrary.previewTruncated;
      case 'zone': return strings.namedSetLibrary.previewZone;
      case 'member': return strings.namedSetLibrary.previewMember;
      default: return strings.namedSetLibrary.previewIncomplete;
    }
  });
  return [...new Set(messages)];
}
