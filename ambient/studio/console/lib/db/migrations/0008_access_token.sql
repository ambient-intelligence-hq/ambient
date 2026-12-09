CREATE TABLE "AccessToken" (
	"createdAt" timestamp DEFAULT now() NOT NULL,
	"hint" varchar(16) NOT NULL,
	"id" uuid PRIMARY KEY DEFAULT gen_random_uuid() NOT NULL,
	"lastUsedAt" timestamp,
	"name" varchar(80) NOT NULL,
	"revokedAt" timestamp,
	"tokenHash" varchar(64) NOT NULL,
	"userId" uuid NOT NULL,
	CONSTRAINT "AccessToken_tokenHash_unique" UNIQUE("tokenHash")
);
--> statement-breakpoint
ALTER TABLE "AccessToken" ADD CONSTRAINT "AccessToken_userId_User_id_fk" FOREIGN KEY ("userId") REFERENCES "public"."User"("id") ON DELETE no action ON UPDATE no action;