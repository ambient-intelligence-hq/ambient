import { OpenTelemetry } from "@ai-sdk/otel";
import { registerOTel } from "@vercel/otel";
import { registerTelemetry } from "ai";
import { engineKeyProblem } from "@/lib/access";

export function register() {
  const problem = engineKeyProblem();
  if (problem) {
    throw new Error(`Refusing to start: ${problem}`);
  }
  registerOTel({ serviceName: "chatbot" });
  registerTelemetry(new OpenTelemetry());
}
