// error-report widget lane: task-runner/maintenance alerts to main render
// the casu error-report component (collapsed face = gloss, expand = verbatim)
// plus the verbatim text floor. verbatim never dropped (oz standing rule).
import { errorReportHtml, errorReportText } from "../../casu/src/components.js";

export function alertWidget(facts) {
  return {
    html: `<style>.error-report{font:inherit}.error-report summary{cursor:pointer}.error-verbatim{white-space:pre-wrap;overflow-wrap:anywhere;font-size:.85em}</style>` +
      errorReportHtml(facts),
    textFloor: errorReportText(facts),
    fallback: `${facts.what} streak ${facts.streak ?? "?"}`,
  };
}
if (import.meta.main) {
  const facts = JSON.parse(process.argv[2]);
  console.log(JSON.stringify(alertWidget(facts)));
}
