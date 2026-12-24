# Beveiligingsbeleid

*[English](SECURITY.md)*

Meld kwetsbaarheden privé via "Report a vulnerability" op GitHub (tab Security), niet in een
publieke issue. Je krijgt binnen een week antwoord.

De code wordt geregeld met hulp van AI op beveiliging nagekeken. Geen enkele menselijke derde partij heeft dit project
tot nu toe geauditeerd.

Ontwerp: sessies staan op de server (HttpOnly-, SameSite=Lax-cookies), de cookie van een aanmelding in de browser
telt alleen samen met een sleutel die in de pagina blijft (niet voor andere apps op dezelfde machine), API-aanroepen die iets
wijzigen vragen een eigen header (CSRF), wachtwoorden gebruiken scrypt, beheeracties vragen TOTP-MFA,
de app stuurt zelf een strikte CSP en de andere security-headers mee (HSTS optioneel met
`LAI_HSTS=1`), geen inline scripts, de dienst draait zonder rechten met systemd-sandboxing, sessies worden
gehasht opgeslagen, TOTP-codes zijn niet opnieuw te gebruiken en er is geen telemetrie. Er zijn maar twee uitgaande verbindingen: de updatecheck (GitHub-API, uit met
`LAI_UPDATE_REPO=off`) en de groottecheck van modellen (`registry.ollama.ai`) als een beheerder erom vraagt.
