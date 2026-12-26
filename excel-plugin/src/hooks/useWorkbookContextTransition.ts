import { useCallback, useEffect, useRef, useState } from 'react';
import { applyContextTransition, type ContextTransitionOptions } from '../functions';
import type { RenewalRefresh } from './sessionRenewal';
import { getApiClientSession, signInGeneration } from '../api/client';
import {
  emptyScope,
  getWorkbookScope,
  publishWorkbookScope,
  withSessionLock,
  sameConnection,
  type ConnectionProfile,
  type WorkbookScopeRecord,
} from '../utils/storage';
import { readWorkbookDateAnchor } from '../utils/excelDates';
import { getWorkbookId } from '../utils/workbookMetadata';
import {
  persistAndReconcile,
  type ContextReadiness,
  type WorkbookScope,
} from '../utils/contextReadiness';

/** A scope change, applied to this workbook's complete saved scope. */
export type WorkbookScopeUpdate = (own: WorkbookScopeRecord) => WorkbookScopeRecord;

/**
 * This workbook's own saved scope when it was saved for the connection the
 * pane is signed in to. A scope saved for another account or server is not
 * this session's to show or publish. A workbook whose id could not be read or
 * saved has no saved scope.
 */
export async function getOwnWorkbookScope(
  profile: ConnectionProfile | null,
): Promise<WorkbookScopeRecord | null> {
  const workbookId = await getWorkbookId();
  const saved = workbookId ? await getWorkbookScope(workbookId) : null;
  if (!saved || !sameConnection(saved.profile, profile)) return null;
  return {
    profile,
    modelContext: saved.modelContext,
    personaId: saved.personaId,
    factGroupId: saved.factGroupId ?? null,
    deployedVersionId: saved.deployedVersionId ?? null,
  };
}

/**
 * Apply `update` to this workbook's own saved scope and publish the complete
 * result.
 */
async function commitWorkbookScope(
  profile: ConnectionProfile | null,
  update: WorkbookScopeUpdate,
  generation: number,
): Promise<void> {
  const { jwt } = getApiClientSession();
  if (!profile || !jwt) throw new Error('No signed-in session for this workbook.');
  const workbookId = await getWorkbookId();
  if (!workbookId) throw new Error('This workbook\'s identity could not be saved with it, so its scope cannot be stored.');
  const own = await getOwnWorkbookScope(profile);
  const next = { ...update(own ?? emptyScope(profile)), profile };
  await publishCurrent(workbookId, next, generation);
}

async function publishCurrent(workbookId: string, scope: WorkbookScopeRecord, generation: number) {
  const dateAnchor = await readWorkbookDateAnchor();
  return withSessionLock(async () => {
    if (generation !== signInGeneration()) return;
    const { jwt, serverUrl } = getApiClientSession();
    if (!jwt || scope.profile?.serverUrl.replace(/\/$/, '') !== serverUrl) {
      throw new Error('No signed-in session for this workbook.');
    }
    await publishWorkbookScope(workbookId, scope, jwt, dateAnchor);
  });
}

/** The scope this pane has committed. Nothing is committed without a session. */
async function readCommittedScope(profile: ConnectionProfile | null): Promise<WorkbookScopeRecord> {
  if (!profile || !getApiClientSession().jwt) return { profile: null, modelContext: null, personaId: null };
  return (await getOwnWorkbookScope(profile)) ?? emptyScope(profile);
}

/** The committed scope follows this workbook's record, not an optimistic UI callback. */
export function useWorkbookContextTransition(
  reconcileView: (scope: WorkbookScope | null) => boolean,
  activeProfile: ConnectionProfile | null,
  renewal?: RenewalRefresh,
) {
  const [readiness, setReadiness] = useState<ContextReadiness>({
    pending: null, committed: null, values: 'pending',
  });
  const committed = useRef<WorkbookScope | null>(null);
  const reconcileViewRef = useRef(reconcileView);
  reconcileViewRef.current = reconcileView;
  const generation = signInGeneration();
  const markPending = useCallback((pending: WorkbookScope) => {
    setReadiness(previous => ({ ...previous, pending, values: 'pending' }));
  }, []);

  /**
   * One scope transition. `update` changes this workbook's scope; `persist`
   * can report a failed selection instead; with neither, the workbook's own scope is published again.
   */
  const apply = useCallback(async (
    options: ContextTransitionOptions & { pending?: WorkbookScope; update?: WorkbookScopeUpdate } = {},
  ): Promise<void> => {
    const sameSession = () => generation === signInGeneration();
    const isCurrent = () => sameSession() && (options.isCurrent?.() ?? true);
    if (!isCurrent()) return;
    setReadiness(previous => ({ ...previous, pending: options.pending ?? previous.pending, values: 'pending' }));
    try {
      await applyContextTransition({
        ...options,
        isCurrent,
        persist: () => sameSession() ? persistAndReconcile(
          options.persist ?? (() => commitWorkbookScope(activeProfile, options.update ?? (own => own), generation)),
          () => readCommittedScope(activeProfile),
          scope => {
            if (!sameSession()) return;
            committed.current = scope;
            // An obsolete write still changed storage. Preserve that fact for
            // the next transition, even while its pending UI remains selected.
            setReadiness(previous => ({ ...previous, committed: scope }));
          },
        ) : Promise.resolve(),
      });
      if (isCurrent()) {
        const aligned = reconcileViewRef.current(committed.current);
        setReadiness({ pending: null, committed: committed.current, values: aligned ? 'submitted' : 'blocked' });
      }
    } catch (error) {
      if (isCurrent()) {
        const aligned = reconcileViewRef.current(committed.current);
        setReadiness({
          pending: null,
          committed: committed.current,
          values: committed.current && aligned ? 'stale' : 'blocked',
        });
      }
      throw error;
    }
  }, [activeProfile, generation]);

  // Token replacement invalidates in-flight formulas, but never changes
  // the selected scope. Only update value readiness, leaving pending user
  // selections and their reconciliation to the owning scope transition.
  useEffect(() => {
    if (!renewal?.isCurrent()) return;
    const isCurrent = renewal.isCurrent;
    setReadiness(previous => previous.values === 'blocked' ? previous : { ...previous, values: 'pending' });
    void applyContextTransition({ isCurrent }).then(() => {
      if (isCurrent()) setReadiness(previous => previous.pending || previous.values === 'blocked' ? previous : {
        ...previous, values: previous.committed ? 'submitted' : 'blocked',
      });
    }, () => {
      if (isCurrent()) setReadiness(previous => previous.pending || previous.values === 'blocked' ? previous : {
        ...previous, values: previous.committed ? 'stale' : 'blocked',
      });
    });
  }, [renewal]);

  return { readiness, apply, markPending };
}
