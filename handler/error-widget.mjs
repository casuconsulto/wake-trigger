// alert deliveries call the component registry and let it handle
// negotiation/rendering/actions; this lane builds nothing itself.
import { renderComponentAs } from "../../casu/src/components.js";

export function alertWidget(facts, permissions = []) {
  const widget = renderComponentAs("error-report", facts,
    { capabilities: ["widget", "text"], prefer: "widget", permissions });
  const floor = renderComponentAs("error-report", facts,
    { capabilities: ["text"] });
  return { widget, textFloor: floor.body,
    fallback: `${facts.what} streak ${facts.streak ?? "?"}` };
}
if (import.meta.main) {
  console.log(JSON.stringify(alertWidget(JSON.parse(process.argv[2]))));
}
