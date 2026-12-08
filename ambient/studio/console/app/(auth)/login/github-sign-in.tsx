import { SubmitButton } from "@/components/chat/submit-button";
import { signInWithGithub } from "../actions";

const MESSAGES: Record<string, string> = {
  AccessDenied:
    "This GitHub account doesn't have access yet. Ask an admin to add it.",
  // Auth.js reports any failure on the server this way, not only missing keys.
  Configuration:
    "Sign-in failed on the server. The Studio's log has the reason.",
  NotConfigured: "GitHub sign-in isn't set up on this server.",
};

// The only way in on a GitHub-only install (STUDIO_ACCESS=github).
export function GithubSignIn({
  configured,
  error,
  next,
}: {
  configured: boolean;
  error?: string;
  next: string;
}) {
  const message = configured
    ? error && (MESSAGES[error] ?? "Sign-in failed. Please try again.")
    : MESSAGES.NotConfigured;
  return (
    <>
      <h1 className="font-semibold text-2xl tracking-tight">Sign in</h1>
      <p className="text-muted-foreground text-sm">
        Use your GitHub account to continue
      </p>
      {message ? (
        <p className="mt-2 text-bad text-sm" role="alert">
          {message}
        </p>
      ) : null}
      <form action={signInWithGithub} className="mt-4 flex flex-col">
        <input name="next" type="hidden" value={next} />
        <SubmitButton isSuccessful={false}>Continue with GitHub</SubmitButton>
      </form>
    </>
  );
}
