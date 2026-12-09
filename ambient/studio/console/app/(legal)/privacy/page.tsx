import type { Metadata } from "next";
import { connection } from "next/server";
import { Suspense } from "react";
import {
  Contact,
  LegalPage,
  LegalSection,
} from "@/components/legal/legal-page";
import { operator } from "@/lib/legal";

export const metadata: Metadata = { title: "Privacy — Ambient Studio" };

// Rendered per request, so the operator's name and address come from the
// running server's settings rather than the build's.
export default function Page() {
  return (
    <Suspense fallback={<div className="min-h-dvh bg-sidebar" />}>
      <Body />
    </Suspense>
  );
}

async function Body() {
  await connection();
  const { name, contact } = operator();
  return (
    <LegalPage title="Privacy notice" updated="8 December 2026">
      <LegalSection title="In short">
        <p>
          This site is run by {name}. Your searches, your questions, the
          answers, and calls made to the site by AI tools on your behalf are
          stored and are used to run and improve the service. Do not put
          personal or confidential information into a search or a question.
        </p>
      </LegalSection>
      <LegalSection title="What is stored">
        <ul>
          <li>
            <strong>Your account</strong>, when you sign in with GitHub: your
            GitHub user id and login, and the email address and picture GitHub
            shares.
          </li>
          <li>
            <strong>What you ask</strong>: each search and each question, the
            collection it was about, the answer, the moments returned, how long
            it took and what it cost to run, linked to your account when you are
            signed in.
          </li>
          <li>
            <strong>Tool calls</strong>: when an AI assistant uses the site for
            you through the MCP endpoint or the API, each call is stored in the
            same way, linked to the access token it used.
          </li>
          <li>
            <strong>Your chats</strong>, so you can come back to them.
          </li>
          <li>
            <strong>Your network address</strong>, for a short time, to count
            requests against the limits when you are not signed in.
          </li>
        </ul>
      </LegalSection>
      <LegalSection title="What it is used for">
        <ul>
          <li>To answer you, and to show you your own history.</li>
          <li>To keep the site within its limits and to stop abuse.</li>
          <li>
            To improve it: stored searches, questions and answers are read and
            measured to find where search and the answers fall short, and may be
            used to test and tune the system.
          </li>
        </ul>
      </LegalSection>
      <LegalSection title="Who else sees it">
        <p>
          Questions, and the video frames and text needed to answer them, are
          sent to the AI model providers the site uses, who process them to
          produce the answer. Sign-in is handled by GitHub. The data is not
          sold.
        </p>
      </LegalSection>
      <LegalSection title="Cookies">
        <p>
          The site sets a cookie to keep you signed in and one to remember how
          you left the sidebar. It sets no advertising cookies.
        </p>
      </LegalSection>
      <LegalSection title="Your choices and contact">
        <Contact
          contact={contact}
          purpose="You can ask for a copy of what is stored about you, or for it to be deleted."
        />
      </LegalSection>
    </LegalPage>
  );
}
