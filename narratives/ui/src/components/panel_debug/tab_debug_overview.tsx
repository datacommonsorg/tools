/**
 * Copyright 2026 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
 * implied. See the License for the specific language governing
 * permissions and limitations under the License.
 */

/**
 * @fileoverview Overview tab for the turn debug panel: presents query text,
 * outcome details, turn indexing, summary counts, and conversation context.
 */

import {
  DEBUG_OVERVIEW_LABELS,
  DEBUG_PANEL_COPY,
  DEBUG_SECTION_HEADINGS,
  DEBUG_TOKEN_TOTAL_LABELS,
  formatCacheHitRate,
} from '@/src/components/panel_debug/copy_debug';
import type { TurnDebugReport } from '@/src/components/panel_debug/report_debug';
import {
  DEBUG_MONO_TEXT_CLASSES,
  DebugField,
  DebugSection,
} from '@/src/components/panel_debug/section_debug';
import type { ServerDebugReport } from '@/src/types/debug_report';

/** Props for {@link OverviewTab}. */
export interface OverviewTabProps {
  report: TurnDebugReport;
  serverReport?: ServerDebugReport | null;
}

/**
 * Renders the top-level metadata and outcome classification of a chat turn.
 */
export const OverviewTab = ({
  report,
  serverReport = null,
}: OverviewTabProps) => {
  const { outcome, context } = report;

  return (
    <div className="flex flex-col gap-2 text-on-surface">
      <DebugSection label={DEBUG_SECTION_HEADINGS.userQuery}>
        <p className="text-body-medium text-on-surface break-words">
          {report.userMessage}
        </p>
      </DebugSection>

      <DebugSection label={DEBUG_SECTION_HEADINGS.turnOutcome}>
        <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 text-body-medium">
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.kind}
            value={outcome.kind}
            valueClassName="font-medium"
          />
          {'reason' in outcome && (
            <DebugField
              label={DEBUG_OVERVIEW_LABELS.terminalReason}
              value={
                serverReport?.terminalReason ??
                outcome.reason ??
                DEBUG_PANEL_COPY.noneFallback
              }
            />
          )}
          {serverReport && (
            <>
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.serverTerminalState}
                value={serverReport.terminalState}
              />
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.clarification}
                value={
                  serverReport.isClarification
                    ? DEBUG_PANEL_COPY.yes
                    : DEBUG_PANEL_COPY.no
                }
              />
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.queryPattern}
                value={serverReport.pattern ?? DEBUG_PANEL_COPY.noneFallback}
              />
            </>
          )}
          {outcome.kind === 'done' && (
            <DebugField
              label={DEBUG_OVERVIEW_LABELS.truncated}
              value={
                outcome.truncated ? DEBUG_PANEL_COPY.yes : DEBUG_PANEL_COPY.no
              }
            />
          )}
          {outcome.kind === 'refused' && (
            <DebugField
              label={DEBUG_OVERVIEW_LABELS.refusalMessage}
              value={outcome.message}
              spanTwo
              valueClassName="break-words"
            />
          )}
          {outcome.kind === 'error' && (
            <DebugField
              label={DEBUG_OVERVIEW_LABELS.errorDetail}
              value={outcome.error}
              spanTwo
              valueClassName="break-words text-error"
            />
          )}
          {outcome.kind === 'in_progress' && (
            <DebugField
              label={DEBUG_OVERVIEW_LABELS.pipelinePhase}
              value={outcome.phase}
            />
          )}
        </dl>
      </DebugSection>

      <DebugSection label={DEBUG_SECTION_HEADINGS.turnIdentifiers}>
        <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-2 text-body-medium">
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.turnIndex}
            value={
              report.turnIndex !== null
                ? report.turnIndex
                : DEBUG_PANEL_COPY.noneFallback
            }
          />
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.idempotencyKey}
            value={report.idempotencyKey ?? DEBUG_PANEL_COPY.noneFallback}
            valueClassName={`${DEBUG_MONO_TEXT_CLASSES} break-all`}
          />
          {serverReport && (
            <DebugField
              label={DEBUG_OVERVIEW_LABELS.serverTurnId}
              value={serverReport.turnId}
              valueClassName={`${DEBUG_MONO_TEXT_CLASSES} break-all`}
            />
          )}
        </dl>
      </DebugSection>

      <DebugSection label={DEBUG_SECTION_HEADINGS.summaryCounts}>
        <dl className="grid grid-cols-2 sm:grid-cols-4 gap-x-4 gap-y-2 text-body-medium">
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.toolCalls}
            value={report.trajectory.toolCalls.length}
            valueClassName="font-medium"
          />
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.thoughts}
            value={report.trajectory.thoughts.length}
            valueClassName="font-medium"
          />
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.answerBlocks}
            value={report.response.blocks.length}
            valueClassName="font-medium"
          />
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.citations}
            value={report.response.provenance.length}
            valueClassName="font-medium"
          />
          {serverReport && (
            <>
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.cachedTables}
                value={serverReport.tables.length}
                valueClassName="font-medium"
              />
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.mcpIterations}
                value={serverReport.mcpIterations}
                valueClassName="font-medium"
              />
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.processingRetries}
                value={serverReport.processingRetries}
                valueClassName="font-medium"
              />
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.chartsEmittedRejected}
                value={`${serverReport.chartsEmitted} / ${serverReport.chartsRejected}`}
                valueClassName="font-medium"
              />
              <DebugField
                label={DEBUG_OVERVIEW_LABELS.title}
                value={
                  serverReport.titleOutcome ?? DEBUG_PANEL_COPY.noneFallback
                }
                valueClassName="font-medium"
              />
              <DebugField
                label={DEBUG_TOKEN_TOTAL_LABELS.totalTokens}
                value={serverReport.tokens.totalTokenCount.toLocaleString()}
                valueClassName="font-medium"
              />
              <DebugField
                label={DEBUG_TOKEN_TOTAL_LABELS.cacheHitRate}
                value={formatCacheHitRate(
                  serverReport.tokens.promptTokenCount,
                  serverReport.tokens.cachedContentTokenCount,
                )}
                valueClassName="font-medium"
              />
            </>
          )}
        </dl>
      </DebugSection>

      <DebugSection label={DEBUG_SECTION_HEADINGS.conversationContext}>
        <dl className="flex flex-col gap-2 text-body-medium">
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.signedInWindow}
            value={
              context.signedInWindow
                ? DEBUG_PANEL_COPY.yes
                : DEBUG_PANEL_COPY.no
            }
          />
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.compactedSummary}
            value={context.compactedSummary ?? DEBUG_PANEL_COPY.noneFallback}
          />
          <DebugField
            label={DEBUG_OVERVIEW_LABELS.stateSlots}
            value={
              context.stateSlots &&
              Object.keys(context.stateSlots).length > 0 ? (
                <pre
                  className={`p-3 rounded-lg bg-surface border border-outline text-on-surface ${DEBUG_MONO_TEXT_CLASSES} overflow-x-auto whitespace-pre-wrap`}
                >
                  {JSON.stringify(context.stateSlots, null, 2)}
                </pre>
              ) : (
                DEBUG_PANEL_COPY.noneFallback
              )
            }
          />
        </dl>
      </DebugSection>
    </div>
  );
};
