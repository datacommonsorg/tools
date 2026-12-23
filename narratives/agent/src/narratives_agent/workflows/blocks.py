# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Splits the streamed synthesis answer into text and chart blocks.

`BlockSplitter` turns the streamed Markdown into interleaved `TextBlock` and
`ChartBlock` items as the text arrives, resolving each fenced `chart` block
through a caller-supplied `ChartResolver`.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import ValidationError

from narratives_agent.workflows.charts import (
    MAX_CHARTS_PER_TURN,
    ChartRejection,
    ChartRejectionReason,
    ChartSpecification,
    ResolvedChart,
    parse_chart_specification,
)
from narratives_agent.workflows.data_gaps import (
    DataGaps,
    DataGapsCollector,
    is_data_gaps_label,
)

__all__ = [
    "BlockCallback",
    "BlockSplitter",
    "ChartBlock",
    "ChartResolver",
    "SynthesisBlock",
    "TextBlock",
]

logger = logging.getLogger(__name__)

# Info string on fenced code blocks that carry chart specifications.
_CHART_FENCE_TAG = "chart"
# Matches a Markdown code fence line with any leading whitespace, capturing
# the fence characters and the first word of its info string, which is empty
# on a bare fence. As in CommonMark, a backtick fence's info string holds no
# backtick, while a tilde fence's may hold any character.
_FENCE_LINE = re.compile(
    r"^\s*(?:(?P<backticks>`{3,})\s*(?P<backtick_info>[^\s`]*)(?:\s[^`]*)?"
    r"|(?P<tildes>~{3,})\s*(?P<tilde_info>\S*)(?:\s.*)?)$"
)
# Matches a line that opens a list item or a table row.
_STATS_LINE_START = re.compile(r"\s*(?:[-*+]\s|\d+[.)]\s|\|)")
# Matches a lead-in line: one line, not a heading, quote, list item, or table
# row, that ends with a colon, optionally inside bold or italics.
_LEAD_IN_LINE = re.compile(r"(?![#>|]|[-*+]\s|\d+[.)]\s).*:[*_]*")
# Matches a Markdown ATX heading line, which the synthesis contract uses for
# a section heading (`## Population by sex`). The UI's `SECTION_HEADING_LINE`
# in `heading_section.tsx` reads the same lines.
_HEADING_LINE = re.compile(r" {0,3}#{1,6}[ \t]+\S.*")


@dataclass(frozen=True)
class TextBlock:
    """One completed Markdown paragraph or fenced block from synthesis.

    Attributes:
        index: The block's position among all emitted blocks, from 0.
        markdown: The block's Markdown, stripped of surrounding whitespace.
        data_gaps: The parsed list of missing measures when the block is the
            answer's Data gaps block, else `None`. `markdown` holds the
            block as the model wrote it either way.
    """

    index: int
    markdown: str
    data_gaps: DataGaps | None = None


@dataclass(frozen=True)
class ChartBlock:
    """One resolved chart block emitted during or after synthesis.

    Attributes:
        index: The block's position among all emitted blocks, from 0.
        chart: The resolved chart.
        standalone: Whether the server supplied the chart, such as a default
            chart appended after the answer, rather than the model placing it
            after the text it illustrates. The app shows a standalone chart
            on its own, never beside the text before it.
    """

    index: int
    chart: ResolvedChart
    standalone: bool = False


# A block a `BlockSplitter` emits: a paragraph or a resolved chart.
type SynthesisBlock = TextBlock | ChartBlock
# Receives each block a `BlockSplitter` emits.
type BlockCallback = Callable[[SynthesisBlock], None]
# Resolves a parsed chart block, or returns a rejection when it cannot be
# drawn.
type ChartResolver = Callable[
    [ChartSpecification], ResolvedChart | ChartRejection
]


@dataclass
class _ChartFence:
    """An open chart block.

    Attributes:
        char: The fence character that opened it, which closes it.
        body: The block's lines so far.
    """

    char: str
    body: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _CodeFence:
    """An open fenced block that is not a chart, kept in the prose.

    Attributes:
        char: The fence character that opened it, which closes it.
        length: How many fence characters opened it; as in CommonMark, only
            a bare fence of at least this many characters closes it.
    """

    char: str
    length: int


@dataclass
class BlockSplitter:
    """Splits the synthesis stream into text and chart blocks as it arrives.

    Feed the stream's text deltas to `feed` and call `finish` once the
    stream ends; a splitter reads one stream. Outside a fenced block, prose
    is split into paragraphs at blank lines, so a list or a table without
    internal blank lines stays in one block; inside a fenced block that is
    not a chart, blank lines are kept. A Markdown heading line is a block of
    its own, and a paragraph that is one lead-in line ending with a colon is
    also ended by a list item or table row on the next line. A section
    heading or a lead-in and the list or table under it are therefore
    separate blocks even without a blank line between them; the app shows a
    heading block as a section heading and pairs a list or table block with
    the chart after it. The first Data gaps label line outside a fenced
    block ends the paragraph before it and opens the Data gaps block, which
    `DataGapsCollector` reads across blank lines until a line that is not
    part of it, a fence line, a heading line, or the end of the stream. The
    block is emitted as one text block that also carries the parsed
    `DataGaps`, unless `should_emit_data_gaps` is `False`, in which case a
    parsed Data gaps block is dropped rather than emitted; when a label lists
    no measure, its lines are split into paragraphs as any other text. A chart
    block opens
    on a line that is only a fence with the `chart` info string, which ends the
    paragraph before it, and closes on a line that is only a bare fence. A JSON
    string cannot span lines, so no line of a chart body is a bare fence. When
    the block closes, its body is parsed as a `ChartSpecification` and resolved.
    A body that is not valid JSON, does not match the grammar, or fails
    resolution is dropped and added to `chart_rejections`, as is a fence still
    open when the stream ends, so a chart block never reaches the reader as
    text. A chart fence line inside a code block the model left open ends that
    code block, which is emitted as text, and opens the chart block. A chart
    fence written inside a line of prose is not a chart block and stays in the
    text.
    Backtick and tilde fences are recognized with any leading whitespace, so
    an over-indented fence never leaks raw JSON into prose. As in CommonMark,
    a code block closes only on a bare fence of its opening character that is
    at least as long as its opening fence, so a longer fence that holds a
    shorter one stays in one text block; a chart block closes on a bare fence
    of its opening character of any length.

    Attributes:
        on_block: Receives each completed `TextBlock` or `ChartBlock`.
        resolve_chart: Resolves a parsed specification, or returns a
            `ChartRejection` when the chart cannot be drawn.
        should_emit_data_gaps: Whether a parsed Data gaps block is emitted.
            When `False`, a parsed Data gaps block is dropped instead of
            reaching the reader or the signed transcript.
    """

    on_block: BlockCallback
    resolve_chart: ChartResolver
    should_emit_data_gaps: bool = True
    _text_blocks: list[str] = field(
        default_factory=list, init=False, repr=False
    )
    _charts: list[ResolvedChart] = field(
        default_factory=list, init=False, repr=False
    )
    _chart_rejections: list[ChartRejection] = field(
        default_factory=list, init=False, repr=False
    )
    _pending: str = field(default="", init=False, repr=False)
    _paragraph: list[str] = field(default_factory=list, init=False, repr=False)
    _open: _ChartFence | _CodeFence | None = field(
        default=None, init=False, repr=False
    )
    _data_gaps: DataGapsCollector | None = field(
        default=None, init=False, repr=False
    )
    _has_seen_data_gaps: bool = field(default=False, init=False, repr=False)
    _next_index: int = field(default=0, init=False, repr=False)
    _finished: bool = field(default=False, init=False, repr=False)

    @property
    def text_blocks(self) -> tuple[str, ...]:
        """The text blocks emitted so far."""
        return tuple(self._text_blocks)

    @property
    def charts(self) -> tuple[ResolvedChart, ...]:
        """The resolved charts emitted so far."""
        return tuple(self._charts)

    @property
    def charts_emitted(self) -> int:
        """How many chart blocks were emitted."""
        return len(self._charts)

    @property
    def chart_rejections(self) -> tuple[ChartRejection, ...]:
        """The chart blocks dropped so far, in the order they were dropped."""
        return tuple(self._chart_rejections)

    @property
    def charts_rejected(self) -> int:
        """How many chart blocks were dropped."""
        return len(self._chart_rejections)

    @property
    def text(self) -> str:
        """The answer text: the text blocks joined by blank lines."""
        return "\n\n".join(self._text_blocks)

    def feed(self, delta: str) -> None:
        """Consumes one text delta, emitting every block it completes.

        A line is processed once its newline arrives, so the result does not
        depend on where the stream splits its deltas.

        Args:
            delta: The next piece of the streamed answer text.

        Returns:
            None. Completed blocks are passed to `on_block`.

        Raises:
            RuntimeError: If `finish` was already called; a splitter reads
                one stream.
        """
        if self._finished:
            raise RuntimeError(
                "BlockSplitter.feed() was called after finish()."
            )
        self._pending += delta
        *lines, self._pending = self._pending.split("\n")
        for line in lines:
            self._consume_line(line.removesuffix("\r"))

    def finish(self) -> None:
        """Flushes the buffered text once the stream has ended.

        Processes the last line, drops a chart fence that is still open and
        counts it in `charts_rejected`, and closes the Data gaps block that
        is still open (emitting or dropping it according to
        `should_emit_data_gaps`, or splitting its lines when it lists no
        measure) or flushes the last paragraph. After
        it, `feed` raises and a second `finish` does nothing, while
        `append_chart` may still add server-supplied charts.

        Returns:
            None. Completed blocks are passed to `on_block`.
        """
        if self._finished:
            return
        self._finished = True
        if self._pending:
            self._consume_line(self._pending.removesuffix("\r"))
            self._pending = ""
        if self._data_gaps is not None:
            self._close_data_gaps(self._data_gaps)
        if isinstance(self._open, _ChartFence):
            # The stream ended inside a chart block, so the block is dropped
            # rather than shown to the reader as raw JSON.
            self._chart_rejections.append(
                ChartRejection(ChartRejectionReason.UNCLOSED_BLOCK, kind=None)
            )
        self._open = None
        self._flush_paragraph()

    def append_chart(self, chart: ResolvedChart) -> None:
        """Emits a chart the server supplied, such as a default chart.

        The chart takes the next block index and is not subject to
        `MAX_CHARTS_PER_TURN`; the caller bounds the charts it appends.

        Args:
            chart: The resolved chart to emit.

        Returns:
            None. The chart block is passed to `on_block`.
        """
        self._charts.append(chart)
        self._emit(
            ChartBlock(index=self._next_index, chart=chart, standalone=True)
        )

    def _consume_line(self, line: str) -> None:
        """Routes one complete line to the open block or the paragraph."""
        fence = _FENCE_LINE.fullmatch(line)
        if self._data_gaps is not None:
            if (
                fence is None
                and _HEADING_LINE.fullmatch(line) is None
                and self._data_gaps.add(line)
            ):
                return
            self._close_data_gaps(self._data_gaps)
        if fence is None:
            self._consume_plain_line(line)
            return
        if fence["backticks"]:
            char, info = "`", fence["backtick_info"].lower()
            length = len(fence["backticks"])
        else:
            char, info = "~", fence["tilde_info"].lower()
            length = len(fence["tildes"])
        match self._open:
            case _ChartFence() as chart:
                # A closing fence carries no info string and repeats the
                # opening character; any other fence line is body.
                if not info and char == chart.char:
                    self._close_chart(chart)
                else:
                    chart.body.append(line)
            case _CodeFence() as code:
                if info == _CHART_FENCE_TAG:
                    # The model left the code block open; it is emitted as
                    # it stands so that the chart's JSON stays out of it.
                    self._open_chart(char)
                    return
                self._paragraph.append(line)
                if not info and char == code.char and length >= code.length:
                    self._open = None
            case None:
                if info == _CHART_FENCE_TAG:
                    self._open_chart(char)
                    return
                self._paragraph.append(line)
                self._open = _CodeFence(char, length)

    def _consume_plain_line(self, line: str) -> None:
        """Adds a line that is not a fence to the open block or paragraph.

        Outside a fenced block, a blank line ends the paragraph, and so does a
        list item or table row after a one-line lead-in paragraph. A Markdown
        heading line ends the paragraph before it and is a paragraph of its
        own. The first Data gaps label line ends the paragraph before it and
        opens the Data gaps block.
        """
        match self._open:
            case _ChartFence() as chart:
                chart.body.append(line)
            case _CodeFence():
                self._paragraph.append(line)
            case None:
                if not line.strip():
                    self._flush_paragraph()
                    return
                if not self._has_seen_data_gaps and is_data_gaps_label(line):
                    self._has_seen_data_gaps = True
                    self._flush_paragraph()
                    self._data_gaps = DataGapsCollector([line])
                    return
                if _HEADING_LINE.fullmatch(line) is not None:
                    self._flush_paragraph()
                    self._paragraph.append(line)
                    self._flush_paragraph()
                    return
                if self._is_lead_in_before(line):
                    self._flush_paragraph()
                self._paragraph.append(line)

    def _is_lead_in_before(self, line: str) -> bool:
        """Returns whether the paragraph is a lead-in line that `line` lists."""
        return (
            len(self._paragraph) == 1
            and _LEAD_IN_LINE.fullmatch(self._paragraph[0].strip()) is not None
            and _STATS_LINE_START.match(line) is not None
        )

    def _open_chart(self, char: str) -> None:
        """Ends the current paragraph and opens a chart block."""
        self._flush_paragraph()
        self._open = _ChartFence(char)

    def _close_chart(self, chart: _ChartFence) -> None:
        """Resolves a closed chart block and emits or counts its chart."""
        self._open = None
        self._accept_chart_body("\n".join(chart.body))

    def _accept_chart_body(self, body: str) -> None:
        """Resolves a chart block body and emits or counts its chart."""
        resolved = self._resolve(body)
        if isinstance(resolved, ChartRejection):
            self._chart_rejections.append(resolved)
            return
        self._charts.append(resolved)
        self._emit(ChartBlock(index=self._next_index, chart=resolved))

    def _resolve(self, body: str) -> ResolvedChart | ChartRejection:
        """Parses and resolves a chart fence body, or returns its rejection.

        A validation failure is logged by its error count only, so the
        model's raw JSON is never written to the log.
        """
        if len(self._charts) >= MAX_CHARTS_PER_TURN:
            logger.info(
                "Chart block dropped: the answer already holds %d charts",
                MAX_CHARTS_PER_TURN,
            )
            return ChartRejection(
                ChartRejectionReason.CHART_LIMIT_REACHED, kind=None
            )
        try:
            spec = parse_chart_specification(body)
        except ValidationError as error:
            logger.info(
                "Chart block rejected: %d validation errors",
                error.error_count(),
            )
            return ChartRejection(
                ChartRejectionReason.INVALID_SPECIFICATION, kind=None
            )
        return self.resolve_chart(spec)

    def _close_data_gaps(self, collector: DataGapsCollector) -> None:
        """Emits or drops the collected Data gaps block, or splits its lines.

        A block that lists no measure is not a Data gaps block, so its
        lines are split as ordinary text; the label line does not open a
        second block. When `should_emit_data_gaps` is `False`, a parsed
        Data gaps block is dropped so an ungrounded section does not reach
        the reader or the signed transcript.
        """
        self._data_gaps = None
        data_gaps = collector.build()
        if data_gaps is None:
            for line in collector.lines:
                self._consume_plain_line(line)
            return
        if not self.should_emit_data_gaps:
            logger.info(
                "Data gaps block dropped: data gaps are disabled for this turn"
            )
            return
        self._emit_text("\n".join(collector.lines).strip(), data_gaps)

    def _flush_paragraph(self) -> None:
        """Emits the buffered paragraph as a text block, unless it is blank."""
        text = "\n".join(self._paragraph).strip()
        self._paragraph = []
        if not text:
            return
        self._emit_text(text)

    def _emit_text(self, text: str, data_gaps: DataGaps | None = None) -> None:
        """Records `text` in the answer text and emits it as a text block."""
        self._text_blocks.append(text)
        self._emit(
            TextBlock(
                index=self._next_index, markdown=text, data_gaps=data_gaps
            )
        )

    def _emit(self, block: SynthesisBlock) -> None:
        """Passes a block to `on_block` and advances the block index."""
        self.on_block(block)
        self._next_index += 1
