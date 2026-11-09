# Venue rules for the account owner's own eligibility call (read 9 Nov 2026)

Source: a Sonnet research lane, 9 Nov 2026, through a summarising fetch tool (quotes are as relayed; read the
linked page before relying on a word). **No eligibility ruling is made here.** Jenson decides, per venue, which
clause applies to him and whether he may use it.

Jenson's facts, kept apart from the rules: Indonesian passport and Indonesian ID card (KTP); studies in Singapore
on a student pass; physically in Singapore.

| Venue / document | Date on page | Restriction basis (as written) | Singapore listed | Indonesia listed | Bots / API | Multiple accounts | VPN / proxy |
|---|---|---|---|---|---|---|---|
| Lighter mainnet ToS, [lighter.xyz/terms](https://lighter.xyz/terms) | 29 Dec 2025 | "reside in, are located in, are incorporated in" | No | No | API terms (s.5); automation not otherwise addressed | not addressed; wash trading banned | no clause; "may log your IP address" to enforce restrictions |
| Lighter on Robinhood Chain points terms s.6, [docs.lighter.xyz](https://docs.lighter.xyz/programs/lighter-on-robinhood-chain-points) | effective 10 Aug 2026 | basis **not stated** (restricted "countries and regions") for the points AND perp trading on the RH instance | **Yes** | No | bots banned only "to manipulate Program metrics" (s.2.D) | Sybil ban (s.2.B); points reversible (s.4) | not mentioned |
| TxFlow Terms of Use cl. 1.3, [txflow.com/terms](https://txflow.com/terms) | no date on page (tracker copy 12 Jul 2026) | "reside in, are located in, have the citizenship of, are incorporated in" (+ registered office / control) | **Yes** | No | **written and express permission** needed for bots (3.1(l)) | not in the ToU (see points terms) | banned (1.4) |
| TxFlow points terms, [docs.txflow.com](https://docs.txflow.com/terms/points-program-terms) | no date | by reference to ToU 1.1 / 1.3 | by reference | by reference | automated farming = Sybil (3.1) | banned for farming (3.1-3.3); clawback even retroactive (3.4) | not mentioned |
| dYdX software terms s.3, [dydx.exchange/terms](https://dydx.exchange/terms) | 12 Mar 2026 | perps: "reside in, are located in, or are operated or controlled from" US / Canada / UK; all software: sanctioned territories (Iran, Cuba, North Korea, Crimea, Donetsk, Luhansk; Syria, Myanmar in annexes) | No | No | not addressed | not addressed | banned ("virtual private network" to circumvent) |

Notes:
- The Lighter-RH list (18 places) is not the Lighter mainnet list: it adds Singapore, Switzerland, UAE, Belarus,
  Myanmar and the Sudans. Do not assume the two are the same.
- dydx.trade's own front-end terms page was not readable (JS); its geo page (23 Apr 2026) lists US, Canada, UK
  and sanctioned countries "including but not limited to" and checks the IP address on each page load.
- Written support replies cited earlier (Lighter 23 Oct, TxFlow) are still not filed in the repo; their scope
  (mainnet or RH, points or trading, bots, residence or location) is unknown.
- A host outside Singapore changes the location the venues see; Jenson's own rule bans location masking.
