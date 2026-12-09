"""Run CLI analyzers with the same target validation as built-in sensors."""

from dataclasses import dataclass

from autorefactor.analyzers.base import AnalyzerContext, AnalyzerPlugin
from autorefactor.domain import AnalysisGoal, Finding, try_make_finding
from autorefactor.sensors.base import AnalysisContext


@dataclass
class StaticSensor:
    id: str
    plugin: AnalyzerPlugin
    goal = AnalysisGoal.STATIC

    def _context(self, ctx: AnalysisContext) -> AnalyzerContext:
        return AnalyzerContext(
            ctx.workspace, list(ctx.repos), ctx.units_list(), ctx.config
        )

    def available(self, ctx: AnalysisContext) -> bool:
        return self.plugin.available(self._context(ctx))

    def collect(self, ctx: AnalysisContext) -> list[Finding]:
        run = self._context(ctx)
        raw = self.plugin.analyze(run)
        errors = [note.detail for note in run.notes if note.status == "error"]
        if errors and not raw:
            raise RuntimeError(" | ".join(errors))
        known = ctx.known_ids()
        findings = []
        for flag in raw:
            finding = try_make_finding(
                **flag.model_dump(exclude={"sensor"}), sensor=self.id, known_ids=known
            )
            if finding:
                findings.append(finding)
        return findings
