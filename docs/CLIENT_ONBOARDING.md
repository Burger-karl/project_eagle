# Sending your e-invoices to NRS with Eagle

A guide for companies that use Eagle to issue Nigerian e-invoices. It explains what Eagle does, what we need from you, and how to prepare invoices from **Sage 200**, **Sage 300** or **Excel**.

---

## 1. What Eagle does for you

Nigeria requires VAT-registered businesses to issue e-invoices through the NRS (Nigeria Revenue Service) e-invoicing platform. Each invoice must reach NRS through an accredited **Access Point Provider (APP)**. NRS then gives the invoice its legal identity: an **IRN** (Invoice Reference Number), a cryptographic stamp (**CSID**) and a **QR code**.

Eagle is the System Integrator software that connects your accounting system to NRS:

```
 Your invoices                Eagle                                  APP                NRS
 ─────────────                ─────                                  ───                ───
 Sage 200   ──┐
 Sage 300   ──┼──>  1. read   2. check against   3. send   ──────>  DigiTax or  ──>  IRN, CSID,
 Excel file ──┘               NRS rules                             Interswitch      QR code
                              4. keep a signed record of every transmission  <──────────────┘
```

1. **Read.** Eagle reads new invoices from Sage (read-only), or from the Excel files you send.
2. **Check.** Every invoice is checked against NRS rules before it leaves: TINs, VAT categories, and totals to the kobo. An invoice that would be rejected is held back, with the reason shown.
3. **Send.** Valid invoices go to NRS through the APP.
4. **Record.** Eagle stores the IRN, CSID and QR code. It also keeps a tamper-evident audit record of every transmission (hash-chained and digitally signed), which you can export for your auditors.

You see every invoice, its status and its IRN on the Eagle dashboard.

---

## 2. Before you start

| You provide | Why |
|---|---|
| Your company's legal name, **TIN**, address and an e-invoicing contact email | They appear as the supplier on every invoice |
| A named finance contact and an IT contact | To approve test results and set up the connection |
| Which source you use: Sage 200, Sage 300, Excel, or a mix | Decides the setup steps below |
| Your **buyers' TINs** for business customers (B2B) and government customers (B2G) | NRS needs the buyer's TIN on every B2B and B2G invoice |
| If you already have an APP account (DigiTax or Interswitch): its details, shared securely | Otherwise we register you with the APP during onboarding |

Never send passwords or API keys by ordinary email. We give you a secure way to share them, and Eagle stores them encrypted.

---

## 3. How onboarding works

| Step | What happens | Who |
|---|---|---|
| 1. Kick-off | We confirm your source system, invoice volumes, special cases (credit notes, zero-rated or exempt sales) and contacts | You and us |
| 2. APP registration | You are registered with the APP. Your account starts in the APP's **sandbox** (test system) | Us, with your details |
| 3. Connect your source | Sage connection set up (section 4 or 5), or Excel template agreed (section 6) | Your IT team and us |
| 4. Buyer TINs | Your B2B and B2G customers are matched to their TINs | Your finance team |
| 5. Sandbox testing | Real invoices from your books are sent to the **sandbox**. Nothing is legally issued. We review every result with you | You and us |
| 6. Sign-off | You confirm the sandbox results match your books | Your finance lead |
| 7. Go live | Your APP account moves to production and Eagle starts issuing real e-invoices | Us |
| 8. First week | We watch every submission with you and fix anything that comes up | You and us |

Sandbox testing usually takes one to two weeks. Most of that time goes on buyer TINs and edge cases in your data.

---

## 4. If you use Sage 200 (Evolution)

### What Eagle needs

- **A read-only SQL Server login** to your Sage 200 company database. Eagle only runs `SELECT` statements. It never writes to your database.
- **Network access** from the Eagle server to your SQL Server. Usually Eagle runs on a machine inside your network, or reaches it over a VPN. Your IT team decides which.
- **Microsoft ODBC Driver 17 for SQL Server** on the machine that runs Eagle. We install it.

Eagle reads these tables: `PostAR` (customer transactions), `InvNum` (invoice headers), `_btblInvoiceLines` (invoice lines), `Client` (customers) and `_etblSystem` (company details).

### How invoices are picked up

- Eagle checks Sage for new invoices every five minutes and carries on from where it stopped. Nothing is sent twice.
- A debit transaction is sent as an invoice and a credit transaction as a credit note.
- **Cash-book receipts and refunds** (transaction code `CBAR`) are not invoices, so Eagle skips them. Tell us if you post other non-invoice transactions to customer accounts, and we exclude those codes too.
- For **sales orders**, only the quantities invoiced in that processing run are sent. Lines not yet invoiced stay out.
- An **invoice-level discount** (`InvDisc`) is spread across the lines, so the totals NRS records match your invoice.

### Buyer TINs

Sage 200 has no standard field for a customer's TIN. You enter each business customer's TIN once on Eagle's **Buyer TINs** page, against their Sage account code. Eagle checks the TIN with the APP when you add it. A customer without a TIN is sent as a consumer sale (B2C).

### Writing the IRN back into Sage (optional)

Eagle always stores the IRN, CSID and QR code. If you also want the IRN on the invoice in Sage, give us Sage 200 API credentials (client ID, site and company). Eagle then writes the IRN into the invoice's **reference** field and the CSID into the **second reference** field, through the Sage API, never directly into the database.

---

## 5. If you use Sage 300

### What Eagle needs

- **A read-only SQL Server login** to your Sage 300 company database, the same way as for Sage 200 (section 4).
- **Network access** from the Eagle server to your SQL Server.

Eagle reads `ARINVOICE` (invoice headers), `ARINVOICED` (invoice lines), `ARCUSTOMER` (customers) and `CSCOMPANY` (company details).

### How invoices are picked up

Eagle checks for new posted documents every five minutes. The transaction type decides what NRS receives:

| Sage 300 type (`TEXTTRX`) | Sent to NRS as |
|---|---|
| 1 | Invoice |
| 2 | Debit note |
| 3 | Credit note |

NRS expects a credit or debit note to name the IRN of the invoice it corrects. During onboarding we agree with you how your notes point to the original invoice, and we test them in the sandbox before go-live.

### Buyer TINs

Add each business customer's TIN on the **Buyer TINs** page against their Sage 300 customer number (`IDCUST`), as for Sage 200. A customer without a TIN is sent as a consumer sale (B2C).

### Writing the IRN back into Sage (optional)

Give us a Sage 300 Web API user (server, company, user name and password). Eagle writes the IRN into the invoice's reference field through the Web API.

---

## 6. If you use Excel

Excel works for any accounting system, and for companies that issue few invoices. You can send files in three ways:

| Method | How it works | Best for |
|---|---|---|
| **Web upload** | Drag the file onto the **Excel intake** page of the dashboard | Occasional files, testing |
| **Watched folder** | Save the file into a shared folder; Eagle picks it up within a minute and moves it to a *Processed* or *Failed* folder | Daily exports from another system |
| **Email** | Send the file as an attachment to a dedicated inbox that Eagle monitors | Teams that already email invoice batches |

### The template

Download the template from the **Excel intake** page (**Download template**). Keep the column headers as they are. Eagle also recognises common alternative names, such as *Customer Name* for *Buyer Name* or *Qty* for *Quantity*.

| Column | Required | Notes |
|---|---|---|
| Invoice Number | Yes | Your own invoice number. Must be unique |
| Invoice Date | Yes | `DD/MM/YYYY` or `YYYY-MM-DD` |
| Buyer Name | Yes | Full company or individual name |
| Buyer TIN | For B2B | Fill it for business customers. Leave it blank for consumers (B2C) |
| Buyer Address | Recommended | NRS accepts an invoice without it, but it is better to include |
| Item Description | Yes | What was sold |
| Quantity | Yes | Use 1 for a service |
| Unit Price (excl VAT) | Yes | Price per unit **before** VAT, in Naira |
| VAT Rate % | No | 7.5 for standard-rated items, 0 for zero-rated items. Blank means 7.5 |
| VAT Amount | No | Calculated if blank |
| Gross Amount | Yes | Line total **including** VAT, in Naira |
| Currency | No | Recorded for reference only. All amounts must be in Naira (NGN) |
| Notes | No | Free text, added to the invoice notes |

### Rules for Excel files

- **One row per invoice line.** An invoice with several lines uses several rows with the **same invoice number**. Eagle groups them into one invoice.
- **Amounts in Naira.** Eagle sends every invoice in NGN. Convert foreign-currency invoices before you add them to the file.
- **File limits:** `.xlsx` or `.csv`, up to 10 MB and 1,000 rows. For more, split the file.
- **The same file twice is refused.** Eagle recognises a file it has already processed, so a re-sent file cannot create duplicates. To correct invoices, put only the corrected rows in a new file.
- **Exempt sales and credit notes** cannot be sent from the standard template yet. Tell us if you need them, and we set up a format for you.

### After you send a file

The **Excel intake** page shows every file. Click a file to see each row and its result:

| Row result | Meaning | What to do |
|---|---|---|
| **Cleared** | NRS accepted it. The IRN is shown | Nothing |
| **Not sent** | The row was incomplete or inconsistent, so Eagle did not send it. The reason is shown, for example a missing buyer name | Correct the row and send it again in a new file |
| **Failed** | The APP or NRS did not accept it, or could not be reached. The reason is shown | Eagle retries connection problems automatically. Fix data problems and send the row again |

---

## 7. Rules that apply to every source

Eagle checks these before anything is sent. They come from NRS and the APPs.

| Rule | What it means for you |
|---|---|
| **VAT** | Standard rate is **7.5%**. Zero-rated lines must be at 0%. Old invoices at 5% are sent at 7.5% |
| **Totals to the kobo** | Line totals, VAT and the invoice total must add up exactly. Eagle reconciles small rounding differences the way NRS calculates them, and holds back an invoice it cannot reconcile |
| **Buyer TIN** | Required for B2B and B2G invoices. Without a valid TIN, an invoice is sent as B2C |
| **Invoice date** | NRS does not accept back-dated invoices, so the invoice is issued with the date it is sent. Your original invoice date goes in the invoice notes |
| **Credit and debit notes** | NRS expects them to refer to the original invoice's IRN. We agree with you during onboarding how your notes identify the original invoice, and test them in the sandbox |
| **Unique numbers** | The same invoice number cannot be issued twice |

---

## 8. Invoice statuses on the dashboard

| Status | Meaning |
|---|---|
| Pending | Read from Sage, waiting to be sent |
| Submitting | Being sent now |
| Cleared | NRS accepted it and issued an IRN |
| Written back | The IRN has also been saved in Sage |
| Failed | Not accepted yet. Eagle retries up to 5 times with growing gaps; after that a person must look at it |
| Rejected | NRS or the APP refused the data. Correct the invoice, then use **Submit again** |
| Cancelled | Cancelled in Sage; never sent |

Each invoice page shows its journey, amounts, lines, every submission attempt and the IRN, which you can copy.

---

## 9. Security and your data

- **Read-only access to your books.** Eagle reads Sage through a read-only login. The only thing it ever writes to Sage is the IRN, and only through the Sage API, only if you ask for it.
- **Credentials encrypted.** Database passwords, API keys and email passwords are encrypted at rest. They are never shown on screen again after you enter them.
- **Signed audit trail.** Every transmission is recorded with its payload fingerprint, the APP's response, and a digital signature (ECDSA P-256). Any later change to a record is detected. You can download the audit report for any date range.
- **Limited access.** Only staff with a dashboard login can see your invoices.
- **Data protection.** Eagle processes your invoice data only to issue your e-invoices, in line with the Nigeria Data Protection Act.

---

## 10. Who does what

| Task | You | Eagle team |
|---|---|---|
| Provide company details, TIN and contacts | ✔ | |
| Register you with the APP and manage the sandbox and live switch | | ✔ |
| Create the read-only SQL login and open network access (Sage) | ✔ | Guides you |
| Install and configure Eagle | | ✔ |
| Enter and maintain buyer TINs | ✔ | Validates them |
| Prepare Excel files to the template (Excel) | ✔ | |
| Review sandbox results and sign off | ✔ | ✔ |
| Monitor submissions and fix technical failures | | ✔ |
| Correct invoice data that NRS rejects | ✔ | Explains the error |

---

## 11. Go-live checklist

- [ ] Company name, TIN and address confirmed
- [ ] APP account created and tested in the sandbox
- [ ] Sage connection tested (Sage users), or template agreed (Excel users)
- [ ] All B2B and B2G customers have a validated TIN
- [ ] At least one week of real invoices sent to the sandbox, with every result reviewed
- [ ] Credit notes, zero-rated sales and discounts tested, if you have them
- [ ] Finance lead has signed off the sandbox results
- [ ] Dashboard logins created for the people who need them
- [ ] Go-live date agreed; APP account moved to production

---

## 12. Common questions

**Does Eagle change anything in my accounts?**
No. Eagle only reads from Sage. If you choose IRN write-back, it adds the IRN to the invoice's reference field through the Sage API, and nothing else.

**What if the internet or NRS is down?**
The invoice stays in Eagle as *Failed* and is retried automatically. Nothing is lost.

**Can I send the same invoice twice by mistake?**
No. Eagle remembers what it has sent from Sage, and refuses an Excel file it has already processed.

**An invoice was rejected. What now?**
Open it on the dashboard to see NRS's reason. Correct the data in Sage or in your Excel file, then use **Submit again** (Sage) or send a new file with the corrected rows (Excel).

**Can I use Sage and Excel together?**
Yes. Every source goes through the same checks and appears on the same dashboard and audit trail.
