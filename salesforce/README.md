# Salesforce setup

What the diagnostic needs in a Salesforce org, as metadata the Salesforce CLI can read and deploy. Retrieved from the
Developer Edition org the POC ran against. Nothing here holds a key, a user or an org id.

| Piece | Files | What it does |
|---|---|---|
| `HubSpot_Id__c` on Account and Contact | `objects/*/fields/HubSpot_Id__c` | External id, unique. Once a record is linked, this is the key between the two systems. |
| `CRM_Reconcile_Seed_Key__c` on Account, Contact, Opportunity | `objects/*/fields/` | External id, unique. Test data only: reloads upsert by it, and the score maps findings to the answer key. |
| `CRM_Reconcile_Batch__c` on Account, Contact, Opportunity | `objects/*/fields/` | Tags each test record. The engine reads only one tag, so nothing else in the org is touched. |
| Account matching rule | `matchingRules/Account` | Similar company name, **or** the same website. |
| Contact matching rule | `matchingRules/Contact` | The same email. |
| Custom duplicate rules | `duplicateRules/*CRM_Reconcile*` | Allow, alert and report, on create and edit. In the browser a rep sees a warning and can save. Through the API the save is refused unless the caller sends `Sforce-Duplicate-Rule-Header: allowSave=true`. |
| Standard duplicate rules | `duplicateRules/*Standard*` | Switched off, so only the rules above decide. |
| Validation rule | `objects/Contact/validationRules` | A new contact needs an account. |
| Integration permission set | `permissionsets/` | For the API-only integration user. Read, create and edit on Account, Contact and Opportunity; no delete, no "modify all". Read on Duplicate Record Sets. |

## Not here

- **The OAuth app.** An External Client App with the client-credentials flow, running as the integration user, with
  the `api` scope. Its metadata names the org and the person who made it, so it stays out; create it in Setup
  (App Manager > New External Client App).
- **The integration user.** Users aren't metadata. Create one on the Salesforce Integration license with the
  "Minimum Access - API Only Integrations" profile, then assign the permission set.

## Deploy to your own org

```sh
sf org login web --alias my-sandbox --instance-url https://<your-domain>.my.salesforce.com
cd salesforce
sf project deploy start --manifest manifest/package.xml --target-org my-sandbox
```

Deploy to a sandbox or a Developer Edition org first. Deploying switches the standard Account and Contact duplicate
rules off; leave those two files out if your org relies on them.

## Known gap

The permission set can edit every field on the three objects and view all records. The engine reads 15 standard
fields plus its own three, and writes back 13 of them, the HubSpot id and the contact's account. Loading test data
also writes Website, Email and the two test fields. A production setup should grant only those.
