import type { WorkbookScopeRecord } from './storage';

/** Scope identities only: never retain the JWT in UI readiness state. */
export interface WorkbookScope {
  profileId: string | null;
  projectId: string | null;
  modelId: string | null;
  personaId: string | null;
  factGroupId?: string | null;
  deployedVersionId?: string | null;
}

export type ValuesRefreshStatus = 'pending' | 'submitted' | 'stale' | 'blocked';

export interface ContextReadiness {
  pending: WorkbookScope | null;
  committed: WorkbookScope | null;
  values: ValuesRefreshStatus;
}

export function workbookScope(context: WorkbookScopeRecord): WorkbookScope {
  return {
    profileId: context.profile?.id ?? null,
    projectId: context.modelContext?.projectId ?? null,
    modelId: context.modelContext?.modelId ?? null,
    personaId: context.personaId,
    factGroupId: context.factGroupId ?? null,
    deployedVersionId: context.deployedVersionId ?? null,
  };
}

/**
 * Reconcile a serialized write against storage even after UI supersession.
 * A rejected write can have partially committed; reading is required in both
 * outcomes. A failed read makes the scope unknown, never the old UI selection.
 */
export async function persistAndReconcile(
  persist: (() => Promise<void>) | undefined,
  read: () => Promise<WorkbookScopeRecord>,
  committed: (scope: WorkbookScope | null) => void,
): Promise<void> {
  try {
    if (persist) await persist();
  } finally {
    try {
      committed(workbookScope(await read()));
    } catch (error) {
      committed(null);
      throw error;
    }
  }
}
