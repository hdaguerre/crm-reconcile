# Org checks, run on the test org

Run on 2026-12-31 with `sf data query` against the Salesforce developer org that holds the synthetic book (read-only).
Each count is the rows the query returned. For a GROUP BY query, that is the number of groups.

| Check | Rows | SOQL |
|---|---:|---|
| Accounts sharing a website | 2 | `SELECT Website, COUNT(Id) FROM Account WHERE Website != null GROUP BY Website HAVING COUNT(Id) > 1` |
| Contacts sharing an email | 1 | `SELECT Email, COUNT(Id) FROM Contact WHERE Email != null GROUP BY Email HAVING COUNT(Id) > 1` |
| Accounts with no website | 4 | `SELECT Id, Name, Owner.Name FROM Account WHERE Website = null` |
| Contacts with no account | 3 | `SELECT Id, Name, Email FROM Contact WHERE AccountId = null` |
| Contacts with no email | 0 | `SELECT Id, Name, Owner.Name FROM Contact WHERE Email = null` |
| Open deals past their close date | 6 | `SELECT Id, Name, StageName, CloseDate, Owner.Name FROM Opportunity WHERE IsClosed = false AND CloseDate < TODAY` |
| Open deals with no contact role | 93 | `SELECT Id, Name, Owner.Name FROM Opportunity WHERE IsClosed = false AND Id NOT IN (SELECT OpportunityId FROM OpportunityContactRole)` |
| Records owned by inactive users | 0 | `SELECT Id, Name, Owner.Name FROM Account WHERE Owner.IsActive = false` |
