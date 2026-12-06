import { CaptureRecord, ReviewState } from '../store';
export const REVIEW_TRANSITIONS: Record<ReviewState, ReviewState[]> = {unreviewed: ['reviewed', 'needs_changes', 'rejected'], needs_changes: ['reviewed', 'rejected', 'unreviewed'], reviewed: ['accepted', 'needs_changes', 'unreviewed'], accepted: ['needs_changes', 'unreviewed'], rejected: ['unreviewed', 'needs_changes'],};
export function canTransition(from: ReviewState, to: ReviewState): boolean {return REVIEW_TRANSITIONS[from]?.includes(to) ?? false;}
export function applyReview(
  record: CaptureRecord,
  to: ReviewState,
  note?: string,
  now?: string,
): CaptureRecord {
  const from = record.reviewState ?? 'unreviewed';
  const stateChanges = from !== to && canTransition(from, to);
  const noteChanges = note !== undefined && note !== record.reviewNote;
  if (!stateChanges && !noteChanges) {return record;}
  return {...record, reviewState: stateChanges ? to : record.reviewState, reviewedAt: stateChanges ? (now ?? new Date().toISOString()) : record.reviewedAt, reviewNote: note !== undefined ? note : record.reviewNote,};
}
