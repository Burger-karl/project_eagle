"""
Sage 200 Evolution (Pastel Evolution) ODBC Client
Updated based on confirmed database structure from Link Options - Yemi.

Confirmed tables and columns:
    PostAR              — AR transaction headers
                          AutoIdx, TxDate, Id, AccountLink, TrCodeID,
                          Debit, Credit, Tax_Amount, fExchangeRate,
                          iCurrencyID, InvNumKey, Reference, cReference2
    Client              — Customer master (DCLink, Account, Name, Physical1-5)
    _btblInvoiceLines   — Line items (iInvoiceID links to PostAR.AutoIdx)
    TrCodes             — Transaction type codes (ID, Code, Description)

From sample data:
    TrCodeID = 38 confirmed as invoice type (Id='OInv', Debit > 0)
    InvNumKey links PostAR to _btblInvoiceLines.iInvoiceID and InvNum.AutoIndex

Not tax invoices, so never read as invoices: cash book rows (PostAR.Id 'CBAR',
TrCode CASH "Cash Payments"), i.e. customer receipts and refunds. The list is
settings.SAGE200_EXCLUDED_TR_TYPES.

InvNum (the source document) carries InvTotExcl and InvDisc (invoice-level
discount %). Sales-order lines can be on the document without being invoiced
(fQtyLastProcess = 0); only the processed quantities belong to the invoice.
"""

import pyodbc
import logging
from datetime import datetime
from contextlib import contextmanager
from typing import List, Dict, Optional

from django.conf import settings

logger = logging.getLogger("apps.sage200")


class Sage200ODBCClient:

    def __init__(self, company):
        self.company   = company
        self._conn_str = company.odbc_connection_string

    @staticmethod
    def excluded_tr_types() -> List[str]:
        """PostAR.Id codes that are not tax invoices (customer receipts, ...)."""
        return [c.strip() for c in getattr(settings, "SAGE200_EXCLUDED_TR_TYPES", ["CBAR"]) if c.strip()]

    @classmethod
    def is_excluded(cls, raw: Dict) -> bool:
        code = str(raw.get("tr_type_code") or "").strip().upper()
        return code in {c.upper() for c in cls.excluded_tr_types()}

    def _exclusion_sql(self, params: list) -> str:
        codes = self.excluded_tr_types()
        if not codes:
            return ""
        params.extend(codes)
        return f" AND ar.Id NOT IN ({', '.join('?' for _ in codes)})"

    @staticmethod
    def _finish_header(inv: Dict) -> Dict:
        debit  = float(inv.get("debit_amount")  or 0)
        credit = float(inv.get("credit_amount") or 0)
        vat    = float(inv.get("vat_amount")    or 0)
        inv["gross_amount"]     = debit if debit > 0 else credit
        inv["vat_amount"]       = abs(vat)
        inv["net_amount"]       = round(inv["gross_amount"] - inv["vat_amount"], 2)
        inv["transaction_type"] = 1 if debit > 0 else 2
        inv["currency_code"]    = "NGN"
        inv["invoice_discount_percent"] = float(inv.get("invoice_discount_percent") or 0)
        return inv

    # ── CONNECTION ────────────────────────────────────────────

    @contextmanager
    def get_connection(self):
        conn = None
        try:
            logger.debug(
                f"[ODBC] Connecting to "
                f"{self.company.mssql_server}/{self.company.mssql_database}"
            )
            conn = pyodbc.connect(self._conn_str, timeout=30)
            conn.autocommit = True
            yield conn
        except pyodbc.Error as e:
            logger.error(f"[ODBC] Connection failed for {self.company.name}: {e}")
            raise Sage200ConnectionError(
                f"Cannot connect to Sage 200 Evolution database "
                f"'{self.company.mssql_database}' on '{self.company.mssql_server}'.\n"
                f"Error: {e}"
            )
        finally:
            if conn:
                conn.close()

    def test_connection(self) -> bool:
        try:
            with self.get_connection() as conn:
                conn.cursor().execute("SELECT 1")
            return True
        except Exception:
            return False

    # ── COMPANY INFO ──────────────────────────────────────────

    def get_company_info(self) -> Dict:
        """Read company details from _etblSystem."""
        sql = """
            SELECT TOP 1
                cOwnEntityName      AS company_name,
                cPhysicalAddress1   AS address1,
                cPhysicalAddress2   AS address2,
                cPhysicalAddress3   AS address3,
                cPhysicalAddress4   AS city,
                cPhysicalPostalCode AS postal_code,
                cTelephone          AS phone,
                cVATNo              AS vat_number
            FROM _etblSystem
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(sql)
                row = cursor.fetchone()
                if row:
                    return self._row_to_dict(cursor, row)
            except Exception as e:
                logger.warning(f"[ODBC] Could not read _etblSystem: {e}")
        return {
            "company_name": self.company.name,
            "address1":     self.company.address,
        }

    # ── INVOICES — MAIN QUERY ─────────────────────────────────

    def get_new_invoices(
        self,
        since: Optional[datetime] = None,
        limit: int = 500,
        after_id: Optional[int] = None,
    ) -> List[Dict]:
        """
        Pull posted AR invoices directly from PostAR table.

        Rows come back in posting order (AutoIdx, which only ever grows), so
        `after_id` works as a bookmark: pass the highest AutoIdx already pulled
        and you get the next `limit` rows after it. Without a bookmark the
        oldest `limit` rows come back every time.

        PostAR confirmed columns:
            AutoIdx, TxDate, Id, AccountLink, TrCodeID,
            Debit, Credit, Tax_Amount, fExchangeRate,
            iCurrencyID, InvNumKey, Reference, cReference2, DTStamp

        TrCodeID=38 confirmed as invoice type from sample data.
        We also pull credit notes (Credit > 0) and debit notes.
        """
        params      = []
        date_filter = self._exclusion_sql(params)

        if since:
            date_filter += " AND ar.TxDate > ?"
            params.append(since)

        if after_id is not None:
            date_filter += " AND ar.AutoIdx > ?"
            params.append(int(after_id))

        sql = f"""
            SELECT TOP {limit}
                ar.AutoIdx          AS invoice_id,
                ar.TxDate           AS invoice_date,
                ar.DTStamp          AS created_at,
                ar.Id               AS tr_type_code,
                ar.TrCodeID         AS tr_code_id,
                ar.Reference        AS invoice_number,
                ar.cReference2      AS reference2,

                ar.AccountLink      AS account_link,
                c.Account           AS account_code,
                c.Name              AS customer_name,
                c.Physical1         AS buyer_address1,
                c.Physical2         AS buyer_address2,
                c.Physical3         AS buyer_address3,
                c.Physical4         AS buyer_city,
                c.Physical5         AS buyer_state,
                c.PhysicalPC        AS buyer_postal,
                c.Email             AS buyer_email,
                c.Telephone         AS buyer_phone,

                ar.Debit            AS debit_amount,
                ar.Credit           AS credit_amount,
                ar.Tax_Amount       AS vat_amount,
                ar.fExchangeRate    AS exchange_rate,
                ar.iCurrencyID      AS currency_id,
                ar.InvNumKey        AS inv_num_key,
                n.InvDisc           AS invoice_discount_percent,
                n.InvTotExcl        AS document_net_amount

            FROM PostAR ar
            LEFT JOIN Client c ON ar.AccountLink = c.DCLink
            LEFT JOIN InvNum n ON n.AutoIndex = ar.InvNumKey AND ar.InvNumKey > 0
            WHERE (ar.Debit > 0 OR ar.Credit > 0)   -- brackets matter: AND binds tighter than OR
            {date_filter}
            ORDER BY ar.AutoIdx ASC
        """

        invoices = []
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows    = cursor.fetchall()
            columns = [col[0] for col in cursor.description]

            for row in rows:
                inv = self._finish_header(dict(zip(columns, row)))

                # Pull line items
                inv_num_key = inv.get("inv_num_key")
                inv["lines"] = (
                    self.get_invoice_lines(conn, inv_num_key)
                    if inv_num_key else []
                )

                invoices.append(inv)

        logger.info(
            f"[ODBC] Pulled {len(invoices)} invoices for {self.company.name}"
        )
        return invoices

    def get_invoice_by_id(self, invoice_id: str) -> Optional[Dict]:
        """Fetch a single invoice by PostAR.AutoIdx."""
        sql = """
            SELECT TOP 1
                ar.AutoIdx          AS invoice_id,
                ar.TxDate           AS invoice_date,
                ar.DTStamp          AS created_at,
                ar.Id               AS tr_type_code,
                ar.TrCodeID         AS tr_code_id,
                ar.Reference        AS invoice_number,
                ar.cReference2      AS reference2,
                ar.AccountLink      AS account_link,
                c.Account           AS account_code,
                c.Name              AS customer_name,
                c.Physical1         AS buyer_address1,
                c.Physical2         AS buyer_address2,
                c.Physical3         AS buyer_address3,
                c.Physical4         AS buyer_city,
                c.PhysicalPC        AS buyer_postal,
                c.Email             AS buyer_email,
                c.Telephone         AS buyer_phone,
                ar.Debit            AS debit_amount,
                ar.Credit           AS credit_amount,
                ar.Tax_Amount       AS vat_amount,
                ar.fExchangeRate    AS exchange_rate,
                ar.iCurrencyID      AS currency_id,
                ar.InvNumKey        AS inv_num_key,
                n.InvDisc           AS invoice_discount_percent,
                n.InvTotExcl        AS document_net_amount
            FROM PostAR ar
            LEFT JOIN Client c ON ar.AccountLink = c.DCLink
            LEFT JOIN InvNum n ON n.AutoIndex = ar.InvNumKey AND ar.InvNumKey > 0
            WHERE ar.AutoIdx = ?
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, [invoice_id])
            row = cursor.fetchone()
            if not row:
                return None
            inv    = self._finish_header(self._row_to_dict(cursor, row))
            inv["lines"]            = self.get_invoice_lines(
                conn, inv.get("inv_num_key")
            )
            return inv

    # ── INVOICE LINES ─────────────────────────────────────────

    def get_invoice_lines(self, conn, inv_num_key) -> List[Dict]:
        """
        Pull line items from _btblInvoiceLines.
        iInvoiceID links to PostAR.AutoIdx (confirmed from InvNumKey).
        """
        if not inv_num_key:
            return []

        sql = """
            SELECT
                ROW_NUMBER() OVER (ORDER BY idInvoiceLines) AS line_number,
                idInvoiceLines                  AS line_id,
                cDescription                    AS description,
                fQuantity                       AS quantity,
                fUnitPriceExcl                  AS unit_price_excl,
                fUnitPriceIncl                  AS unit_price_incl,
                fQuantityLineTotExcl            AS line_net_amount,
                fQuantityLineTotIncl            AS line_gross_amount,
                fQuantityLineTaxAmount          AS vat_amount,
                fTaxRate                        AS vat_rate,
                fLineDiscount                   AS line_discount,
                fQtyLastProcess                 AS qty_invoiced,
                fQtyLastProcessLineTotExcl      AS invoiced_net_amount,
                fQtyLastProcessLineTaxAmount    AS invoiced_vat_amount,
                iStockCodeID                    AS stock_code_id,
                iUnitsOfMeasureID               AS unit_of_measure_id
            FROM _btblInvoiceLines
            WHERE iInvoiceID = ?
            ORDER BY idInvoiceLines ASC
        """
        cursor = conn.cursor()
        cursor.execute(sql, [inv_num_key])
        rows    = cursor.fetchall()
        columns = [col[0] for col in cursor.description]
        return self.invoiced_lines([dict(zip(columns, row)) for row in rows])

    @staticmethod
    def invoiced_lines(lines: List[Dict]) -> List[Dict]:
        """
        A sales order's lines stay on the document after it is invoiced, including
        lines not (yet) invoiced. When the document was processed (any line has a
        processed quantity), keep only what was invoiced, at the invoiced amounts.
        """
        if not any(float(l.get("qty_invoiced") or 0) > 0 for l in lines):
            return lines
        kept = []
        for line in lines:
            qty = float(line.get("qty_invoiced") or 0)
            if qty <= 0:
                continue
            kept.append(dict(line, quantity=qty,
                             line_net_amount=line.get("invoiced_net_amount"),
                             vat_amount=line.get("invoiced_vat_amount")))
        return kept

    # ── CUSTOMERS ─────────────────────────────────────────────

    def get_customer(self, account_link: int) -> Optional[Dict]:
        sql = """
            SELECT
                DCLink      AS account_link,
                Account     AS account_code,
                Name        AS customer_name,
                Physical1   AS address1,
                Physical2   AS address2,
                Physical3   AS address3,
                Physical4   AS city,
                PhysicalPC  AS postal_code,
                Email       AS email
            FROM Client
            WHERE DCLink = ?
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, [account_link])
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_dict(cursor, row)

    def get_all_customers(self) -> List[Dict]:
        """Return all customers — used to populate BuyerTINMapping."""
        sql = """
            SELECT
                DCLink      AS account_link,
                Account     AS account_code,
                Name        AS customer_name,
                Email       AS email
            FROM Client
            ORDER BY Name
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows    = cursor.fetchall()
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns, row)) for row in rows]

    # ── DIAGNOSTICS ───────────────────────────────────────────

    def get_database_info(self) -> Dict:
        sql = "SELECT DB_NAME() AS db_name, @@SERVERNAME AS server_name"
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql)
            row = cursor.fetchone()
            return self._row_to_dict(cursor, row)

    def count_invoices(self) -> int:
        """Count AR transactions with amounts."""
        params = []
        sql = "SELECT COUNT(*) FROM PostAR ar WHERE (ar.Debit > 0 OR ar.Credit > 0)" + self._exclusion_sql(params)
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return cursor.fetchone()[0]

    def get_sample_invoices(self, limit: int = 3) -> List[Dict]:
        """Pull recent invoices without lines — fast diagnostic method."""
        params = []
        exclusion = self._exclusion_sql(params)
        sql = f"""
            SELECT TOP {limit}
                ar.AutoIdx          AS invoice_id,
                ar.Reference        AS invoice_number,
                ar.TxDate           AS invoice_date,
                ar.Id               AS tr_type_code,
                c.Name              AS customer_name,
                ar.Debit            AS debit_amount,
                ar.Credit           AS credit_amount,
                ar.Tax_Amount       AS vat_amount,
                ar.InvNumKey        AS inv_num_key
            FROM PostAR ar
            LEFT JOIN Client c ON ar.AccountLink = c.DCLink
            WHERE (ar.Debit > 0 OR ar.Credit > 0){exclusion}
            ORDER BY ar.TxDate DESC, ar.AutoIdx DESC
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows    = cursor.fetchall()
            columns = [col[0] for col in cursor.description]
            result  = []
            for row in rows:
                inv = dict(zip(columns, row))
                debit  = float(inv.get("debit_amount")  or 0)
                credit = float(inv.get("credit_amount") or 0)
                inv["gross_amount"] = debit if debit > 0 else credit
                result.append(inv)
            return result

    @staticmethod
    def _row_to_dict(cursor, row) -> Dict:
        columns = [col[0] for col in cursor.description]
        return dict(zip(columns, row))


class Sage200ConnectionError(Exception):
    pass


class Sage200DataError(Exception):
    pass

def is_not_an_invoice(raw: Dict) -> bool:
    """True for Sage rows that are not tax invoices (see SAGE200_EXCLUDED_TR_TYPES)."""
    return Sage200ODBCClient.is_excluded(raw)


def excluded_record_ids(client: "Sage200ODBCClient") -> List[str]:
    """Sage record numbers (PostAR.AutoIdx) of rows that are not tax invoices."""
    codes = client.excluded_tr_types()
    if not codes:
        return []
    sql = f"SELECT AutoIdx FROM PostAR WHERE Id IN ({', '.join('?' for _ in codes)})"
    with client.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, codes)
        return [str(r[0]) for r in cursor.fetchall()]
