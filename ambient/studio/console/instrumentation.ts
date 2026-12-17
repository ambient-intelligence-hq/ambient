import { OpenTelemetry } from "@ai-sdk/otel";
import { registerOTel } from "@vercel/otel";
import { registerTelemetry } from "ai";
import { engineKeyProblem } from "@/lib/access";

export async function register() {
  const problem = engineKeyProblem();
  if (problem) {
    throw new Error(`Refusing to start: ${problem}`);
  }
  if (process.env.NEXT_RUNTIME === "nodejs") {
    // Member keys are made with node:crypto, on the server only.
    const { memberKeyConfigError } = await import("@/lib/ambient/engine-auth");
    const memberProblem = memberKeyConfigError();
    if (memberProblem) {
      throw new Error(`Refusing to start: ${memberProblem}`);
    }
  }
  registerOTel({ serviceName: "chatbot" });
  registerTelemetry(new OpenTelemetry());
}
