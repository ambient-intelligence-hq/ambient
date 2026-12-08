import type { Metadata } from "next";
import { connection } from "next/server";
import { Suspense } from "react";
import {
  Contact,
  LegalPage,
  LegalSection,
} from "@/components/legal/legal-page";
import { operator } from "@/lib/legal";

export const metadata: Metadata = { title: "Terms of use — Ambient Studio" };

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
    <LegalPage title="Terms of use" updated="8 December 2026">
      <LegalSection title="What this is">
        <p>
          This site lets you search collections of video and ask questions about
          them. It is run by {name}. By using it you agree to these terms. If
          you do not agree, do not use it.
        </p>
      </LegalSection>
      <LegalSection title="Using the site">
        <ul>
          <li>
            Use it to explore the videos and to build on what you find. Do not
            use it to break the law or to harm other people.
          </li>
          <li>
            Do not try to get around sign-in, limits or access rules, and do not
            load the site with automated requests beyond the limits it sets.
          </li>
          <li>
            Programmatic access (the API and the MCP endpoint) is covered by
            these terms too. Keep your access tokens private; you are
            responsible for what is done with them.
          </li>
        </ul>
      </LegalSection>
      <LegalSection title="The videos">
        <p>
          The videos belong to their owners and are shown under the licences
          listed on the <a href="/attributions">attributions page</a>. Those
          licences, not these terms, decide what you may do with the videos
          themselves. Some are for non-commercial use only.
        </p>
      </LegalSection>
      <LegalSection title="The answers">
        <p>
          Answers are written by AI models. They can be wrong, incomplete or out
          of date, even when they cite a timestamp. Check the cited moment in
          the video before relying on an answer, and do not rely on it for
          decisions about safety, health, law or money.
        </p>
      </LegalSection>
      <LegalSection title="Limits and availability">
        <p>
          The site is provided as it is, without any warranty. It may be slow,
          limited, paused or withdrawn at any time, and collections may be added
          or removed. To the extent the law allows, {name} is not liable for
          loss arising from your use of the site.
        </p>
      </LegalSection>
      <LegalSection title="Changes">
        <p>
          These terms may change. The date at the top shows when they last did.
          Using the site after a change means you accept the new terms.
        </p>
      </LegalSection>
      <LegalSection title="Takedown, abuse and contact">
        <Contact
          contact={contact}
          purpose="If you own a video shown here and want it removed, or you want to report abuse of the site, tell us which collection and video it is."
        />
      </LegalSection>
    </LegalPage>
  );
}
