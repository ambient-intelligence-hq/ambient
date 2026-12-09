CREATE TABLE "ResultPage" (
	"content" json NOT NULL,
	"createdAt" timestamp DEFAULT now() NOT NULL,
	"id" varchar(32) PRIMARY KEY NOT NULL,
	"title" varchar(120) NOT NULL,
	"tokenId" uuid,
	"updatedAt" timestamp DEFAULT now() NOT NULL,
	"userId" uuid NOT NULL
);
--> statement-breakpoint
ALTER TABLE "ResultPage" ADD CONSTRAINT "ResultPage_userId_User_id_fk" FOREIGN KEY ("userId") REFERENCES "public"."User"("id") ON DELETE no action ON UPDATE no action;