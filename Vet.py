# Pink Paws — veterinārās klīnikas mācību vietne.
# Python 3 + SQLite + HTML + CSS. Papildu bibliotēkas nav nepieciešamas.
import argparse
import secrets
import time
from http.cookies import SimpleCookie, CookieError
import sqlite3
import unicodedata
import webbrowser
from datetime import date
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DB_PATH = Path(__file__).with_name('veterinar.db')
ADMIN_LOGIN = 'admin'
ADMIN_PASSWORD = 'PinkPaws-4827'  # Šeit var mainīt administratora paroli.
SESSIONS = {}  # Sesijas glabājas tikai programmas atmiņā.
SESSION_SECONDS = 7200


def connect():
    # mode=rw neļauj nejauši izveidot tukšu datubāzi.
    db = sqlite3.connect(DB_PATH.resolve().as_uri() + '?mode=rw', uri=True)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    return db


def read_data(db):
    # Publiskajai lapai nav vajadzīgi klientu personas dati.
    pet_count = db.execute('SELECT COUNT(*) FROM Dzivnieki').fetchone()[0]
    doctors = db.execute('SELECT * FROM Veterinari ORDER BY vards').fetchall()
    services = db.execute('SELECT * FROM Pakalpojumi ORDER BY nosaukums').fetchall()
    return pet_count, doctors, services


def read_visits(db):
    # Šo vaicājumu izmanto tikai pēc administratora autorizācijas.
    return db.execute('''SELECT v.id_vizit, v.vizit_datums, v.statuss,
        d.vards AS pet, i.vards || ' ' || i.uzvards AS owner,
        i.talrunis, i.epasts, p.nosaukums AS service,
        a.vards || ' ' || a.uzvards AS doctor
        FROM Vizites v LEFT JOIN Dzivnieki d ON v.id_dzivnieki = d.id_dzivnieks
        LEFT JOIN Ipasnieki i ON d.id_ipasnieks = i.id_ipasnieks
        LEFT JOIN Pakalpojumi p ON v.id_pakalpojumi = p.id_pakalpojums
        LEFT JOIN Veterinari a ON v.id_arsts = a.id_arsts
        ORDER BY v.vizit_datums DESC, v.id_vizit DESC''').fetchall()


# Pakalpojumu un specializāciju atslēgvārdi (bez garumzīmēm).
# Ja pakalpojums nav atpazīts, nejaušs ārsts netiek piedāvāts.
GENERAL = ('terap', 'vispar', 'profilakt', 'general', 'iekskig', 'intern', 'vakcin')
SPECIALTIES = [
    (('zob', 'stomat', 'dent'), ('zob', 'stomat', 'dent')),
    (('steriliz', 'kastr', 'operacij', 'kirurg', 'suv', 'brucu'), ('kirurg', 'surgery')),
    (('ortoped', 'luzum', 'locitav'), ('ortoped', 'traumat')),
    (('dermat', 'adas', 'alerg'), ('dermat', 'adas', 'alerg')),
    (('oftalm', 'acu', 'redzes'), ('oftalm', 'acu')),
    (('kardiolog', 'sirds'), ('kardiolog', 'sirds')),
    (('neirolog',), ('neirolog',)),
    (('rentgen', 'ultrason', 'sonograf', 'usg', 'radiolog', 'atteldiagn'),
        ('diagnost', 'radiolog', 'rentgen', 'ultrason', 'sonograf')),
    (('analiz', 'laborator', 'asins', 'urina'), ('laborator', 'diagnost', 'analiz')),
    (('vakcin', 'pote', 'cip', 'mikrocip', 'attarp', 'parazit', 'apskat',
      'konsult', 'profilakt', 'terap', 'veselib', 'parbaud', 'izmekles'), GENERAL),
    (('eksot',), ('eksot',)),
    (('uztur', 'diet'), ('uztur', 'diet')),
    (('groom', 'kopsa', 'nagu', 'friz', 'mazgas'), ('groom', 'kopsa', 'friz')),
]


def normal(text):
    # Salīdzināšana darbojas arī tad, ja datubāzē nav diakritisko zīmju.
    return ''.join(c for c in unicodedata.normalize('NFD', str(text or '').lower())
                   if not unicodedata.combining(c))


def suitable_doctors(service, doctors):
    name = normal(service['nosaukums'])
    for service_words, doctor_words in SPECIALTIES:
        if any(word in name for word in service_words):
            return [d for d in doctors if any(word in normal(d['specializacija'])
                                              for word in doctor_words)]
    return []


def book_visit(db, form):
    # Nolasām un pārbaudām formas datus.
    def text(key):
        return form.get(key, [''])[0].strip()

    species = int(text('species'))
    doctor = int(text('doctor'))
    service = int(text('service'))
    pet_name = text('pet_name')
    first_name = text('first_name')
    last_name = text('last_name')
    phone = text('phone')
    email = text('email')
    weight = float(text('weight').replace(',', '.'))
    birthday = date.fromisoformat(text('birthday'))
    day = date.fromisoformat(text('day'))

    if not (pet_name and first_name and last_name and phone):
        raise ValueError('Aizpildiet obligātos laukus.')
    if not 0 < weight <= 1000 or birthday > date.today():
        raise ValueError('Pārbaudiet dzīvnieka svaru un dzimšanas datumu.')
    if day < date.today():
        raise ValueError('Nevar izvēlēties pagājušu vizītes datumu.')
    if any(len(v) > 120 for v in
                                (pet_name, first_name, last_name, phone, email)):
        raise ValueError('Ievadītais teksts ir pārāk garš.')
    if email and ('@' not in email or email.startswith('@') or email.endswith('@')):
        raise ValueError('Pārbaudiet e-pasta adresi.')
    for table, field, value in [('Suga', 'id_suga', species),
                                ('Veterinari', 'id_arsts', doctor),
                                ('Pakalpojumi', 'id_pakalpojums', service)]:
        if not db.execute(f'SELECT 1 FROM {table} WHERE {field} = ?', (value,)).fetchone():
            raise ValueError('Izvēlieties esošu sugu, ārstu un pakalpojumu.')

    # Pārbaudām ārsta specializāciju arī serverī, ne tikai pārlūkā.
    selected_service = db.execute('SELECT * FROM Pakalpojumi WHERE id_pakalpojums = ?',
                                  (service,)).fetchone()
    all_doctors = db.execute('SELECT * FROM Veterinari ORDER BY vards, uzvards').fetchall()
    if doctor not in [d['id_arsts'] for d in suitable_doctors(selected_service, all_doctors)]:
        raise ValueError('Izvēlētais veterinārārsts neatbilst pakalpojumam.')

    # Viena transakcija: ja kāds INSERT neizdodas, nekas netiek saglabāts.
    with db:
        owner = db.execute('''INSERT INTO Ipasnieki
            (vards, uzvards, talrunis, epasts) VALUES (?, ?, ?, ?)''',
            (first_name, last_name, phone, email))
        owner_id = owner.lastrowid

        pet = db.execute('''INSERT INTO Dzivnieki
            (id_ipasnieks, id_suga, svars, dzim_datums, vards)
            VALUES (?, ?, ?, ?, ?)''',
            (owner_id, species, weight, birthday.isoformat(), pet_name))
        pet_id = pet.lastrowid

        db.execute('''INSERT INTO Vizites
            (id_dzivnieki, id_pakalpojumi, id_arsts, vizit_datums, diagnoze, statuss)
            VALUES (?, ?, ?, ?, ?, ?)''',
            (pet_id, service, doctor, day.isoformat(), '', 'Plānota'))


def e(value):
    # Aizstāj īpašās HTML rakstzīmes datos.
    return escape(str(value if value is not None else '—'))


def option(value, label):
    return f'<option value="{e(value)}">{e(label)}</option>'


def page(db, message='', error=False):
    pet_count, doctors, services = read_data(db)
    service_cards = ''.join(f'''<article class="card service">
        <h3>{e(s['nosaukums'])}</h3><strong class="price">{s['cena']:.2f} €</strong>
        </article>''' for s in services)
    doctor_cards = ''.join(f'''<article class="card">
        <h3>{e(d['vards'])} {e(d['uzvards'])}</h3>
        <p>{e(d['specializacija'])}</p></article>''' for d in doctors)
    species = db.execute('SELECT * FROM Suga ORDER BY nosaukums, skirne').fetchall()
    species_options = ''.join(option(s['id_suga'], s['nosaukums'] +
        (' — ' + s['skirne'] if s['skirne'] else '')) for s in species)
    # Katram ārstam pievienojam to pakalpojumu ID, kuri atbilst specializācijai.
    doctor_options = ''
    for d in doctors:
        ids = ' '.join(str(s['id_pakalpojums']) for s in services
                       if d['id_arsts'] in [a['id_arsts'] for a in suitable_doctors(s, doctors)])
        label = f"{d['vards']} {d['uzvards']} — {d['specializacija']}"
        doctor_options += f'<option value="{e(d["id_arsts"])}" data-services="{e(ids)}">{e(label)}</option>'
    service_options = ''.join(option(s['id_pakalpojums'], f"{s['nosaukums']} — {s['cena']:.2f} €") for s in services)
    notice = f'<p class="notice {"error" if error else ""}" role="status">{e(message)}</p>' if message else ''
    can_book = 'true' if species and doctors and services else 'false'

    return f'''<!DOCTYPE html>
    <html lang="lv"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Pink Paws | Veterinārā klīnika</title><style>{CSS}</style></head>
    <body>
    <header><nav class="wrap">
        <a class="logo" href="#home">Pink Paws</a>
        <div class="links"><a href="#services">Pakalpojumi</a>
        <a href="#doctors">Veterinārārsti</a><a href="/admin">Administratoram</a></div>
        <a class="button small" href="#booking">Pieteikt vizīti</a>
    </nav></header>
    <main class="wrap" id="home">
    <section class="hero">
        <div><p class="hero-label">Veterinārā klīnika</p>
        <h1>Rūpes par Jūsu<br>mājdzīvnieku</h1>
        <p>Laipni lūdzam Pink Paws! Iepazīstieties ar mūsu pakalpojumiem,
        veterinārārstiem un piesakiet savu mājdzīvnieku vizītei.</p>
        <a class="button" href="#booking">Pieteikt vizīti</a>
        <a class="secondary" href="#services">Apskatīt pakalpojumus</a></div>
        <aside class="hero-note"><h3>Kā pieteikt vizīti?</h3>
        <ol><li>Izvēlieties dzīvnieka sugu un ievadiet tā datus.</li><li>Norādiet īpašnieku un izvēlieties pakalpojumu. Vietne piedāvās atbilstošu ārstu.</li>
        <li>Izvēlieties datumu un saglabājiet pieteikumu.</li></ol></aside>
    </section>
    <div class="facts"><div><b>{pet_count}</b><span>pacienti</span></div>
        <div><b>{len(doctors)}</b><span>veterinārārsti</span></div>
        <div><b>{len(services)}</b><span>pakalpojumi</span></div></div>
    <section id="services"><h2>Pakalpojumi un cenas</h2>
        <p class="subtitle">Klīnikā pieejamie pakalpojumi.</p>
        <div class="grid services">{service_cards or '<p>Pakalpojumi vēl nav pievienoti.</p>'}</div></section>
    <section id="doctors"><h2>Mūsu veterinārārsti</h2>
        <p class="subtitle">Veterinārārsti un viņu specializācija.</p>
        <div class="grid people">{doctor_cards or '<p>Nav pievienotu veterinārārstu.</p>'}</div></section>
    <section id="booking" class="booking"><div><h2>Pieteikt vizīti</h2>
        <p>Reģistrējiet jaunu mājdzīvnieku un piesakiet to vizītei. Informācija tiks saglabāta datubāzē.</p>
        <p>Var izvēlēties vizītes datumu, bet konkrēts pieņemšanas laiks netiek rezervēts.</p>
        <p>Mācību projektā izmantojiet tikai izdomātus personas datus.</p></div>
        <form action="/book" method="post"><h3>Jauns pieteikums</h3>{notice}
        <h4>Informācija par mājdzīvnieku</h4>
        <label>Dzīvnieka suga un šķirne<select name="species" required><option value="">Izvēlieties dzīvnieku</option>{species_options}</select></label>
        <label>Dzīvnieka vārds<input name="pet_name" maxlength="120" required></label>
        <label>Svars (kg)<input type="number" name="weight" min="0.01" max="1000" step="0.01" required></label>
        <label>Dzimšanas datums<input type="date" name="birthday" max="{date.today().isoformat()}" required></label>
        <h4>Informācija par īpašnieku</h4>
        <label>Vārds<input name="first_name" maxlength="120" required></label>
        <label>Uzvārds<input name="last_name" maxlength="120" required></label>
        <label>Tālrunis<input type="tel" name="phone" maxlength="120" required></label>
        <label>E-pasts (nav obligāti)<input type="email" name="email" maxlength="120"></label>
        <h4>Informācija par vizīti</h4>
        <label>Pakalpojums<select id="service" name="service" required><option value="">Izvēlieties pakalpojumu</option>{service_options}</select></label>
        <label>Veterinārārsts<select id="doctor" name="doctor" required disabled>{doctor_options}</select></label>
        <small id="doctor-note" aria-live="polite">Vispirms izvēlieties pakalpojumu.</small>
        <label>Datums<input type="date" name="day" min="{date.today().isoformat()}" required></label>
        <button id="book-button" class="button" disabled>Saglabāt vizīti</button></form></section>
    </main><footer><div class="wrap foot"><b>Pink Paws</b>
        <span>Veterinārā klīnika · Mācību projekts</span><a href="/admin">Administratoram</a><a href="#home">Uz lapas sākumu</a></div></footer>
    <script>const canBook = {can_book};</script>
    <script>{JS}</script></body></html>'''


# JavaScript atjauno ārstu sarakstu uzreiz pēc pakalpojuma izvēles.
JS = """
const service = document.getElementById('service');
const doctor = document.getElementById('doctor');
const note = document.getElementById('doctor-note');
const button = document.getElementById('book-button');
const allDoctors = Array.from(doctor.options);

function updateDoctors() {
    doctor.innerHTML = '';
    const matching = allDoctors.filter(d => service.value &&
        d.dataset.services.split(' ').includes(service.value));
    if (matching.length) {
        matching.forEach(d => doctor.appendChild(d.cloneNode(true)));
        doctor.selectedIndex = 0;
        doctor.disabled = false;
        button.disabled = !canBook;
        note.textContent = matching.length === 1
            ? 'Automātiski izvēlēts atbilstošs speciālists.'
            : 'Izvēlēts atbilstošs ārsts. Varat izvēlēties arī citu speciālistu no saraksta.';
    } else {
        doctor.add(new Option('—', ''));
        doctor.disabled = true;
        button.disabled = true;
        note.textContent = service.value
            ? 'Šim pakalpojumam nav atrasts atbilstošs speciālists.'
            : 'Vispirms izvēlieties pakalpojumu.';
    }
}
service.addEventListener('change', updateDoctors);
updateDoctors();
"""

# CSS nosaka vietnes krāsas, izkārtojumu un elementu izmērus.
CSS = '''
* { box-sizing: border-box; }
html { scroll-behavior: smooth; scroll-padding-top: 85px; }
body { margin: 0; background: #fff9fb; color: #49353f; font: 16px/1.6 Arial, sans-serif; }
a { color: inherit; text-decoration: none; }
a:hover { color: #9c426c; }
button, input, select, textarea { font: inherit; }
.wrap { width: min(1120px, 92%); margin: auto; }
header { background: white; border-bottom: 1px solid #eddbe3; position: sticky; top: 0; z-index: 5; }
nav { min-height: 72px; display: flex; align-items: center; justify-content: space-between; gap: 20px; }
.logo { font-size: 26px; font-weight: bold; color: #963f68; white-space: nowrap; }
.links { display: flex; gap: 22px; font-size: 15px; flex-wrap: wrap; }
.button { display: inline-block; background: #aa4e78; color: white; border: 0;
    border-radius: 8px; padding: 11px 20px; cursor: pointer; font-weight: bold; }
.button:hover { background: #903e63; color: white; }
.button:disabled { opacity: .5; cursor: not-allowed; }
.small { padding: 9px 16px; font-size: 14px; white-space: nowrap; }
.secondary { display: inline-block; margin: 10px 0 0 14px; color: #913e63; font-size: 14px; }
.hero { margin: 30px 0 18px; padding: 36px 40px; min-height: 325px;
    background: #f9e3ed; border: 1px solid #f1d8e4; border-radius: 20px;
    display: grid; grid-template-columns: 1.35fr 1fr; gap: 36px; align-items: center; }
.hero-label { color: #91486a; font-size: 15px; }
.hero h1 { font-size: clamp(32px, 4vw, 48px); line-height: 1.15; margin: 8px 0 16px; color: #663b51; }
.hero p { max-width: 520px; margin-bottom: 18px; }
.hero-note { background: #fffafd; border: 1px solid #edd3df; border-radius: 12px; padding: 24px; }
.hero-note h3 { font-size: 20px; color: #874363; }
.hero-note ol { padding-left: 22px; margin-bottom: 0; }
.hero-note li { padding: 5px 0; }
.facts { display: grid; grid-template-columns: repeat(3, 1fr); background: white;
    border: 1px solid #eddbe3; border-radius: 12px; margin-bottom: 38px; padding: 16px 0; }
.facts div { display: flex; justify-content: center; align-items: center; gap: 10px; border-right: 1px solid #eddbe3; }
.facts div:last-child { border: 0; }
.facts b { font-size: 27px; color: #a44c74; }
.facts span { color: #715661; font-size: 14px; }
section:not(.hero) { margin-bottom: 40px; }
h2 { color: #663b51; font-size: 28px; line-height: 1.25; margin: 0 0 8px; }
h3 { font-size: 17px; line-height: 1.4; margin: 0; }
p { margin: 8px 0; }
.subtitle { color: #745a67; margin-bottom: 16px; }
.grid { display: grid; gap: 14px; }
.services { grid-template-columns: repeat(2, 1fr); }
.people { grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); }
.card { background: white; border: 1px solid #eddbe3; border-radius: 12px; padding: 18px; }
.card p, .card small { color: #745a67; font-size: 14px; }
.service { display: flex; justify-content: space-between; align-items: center; gap: 14px; }
.price { color: #963f68; white-space: nowrap; }
.booking { background: #f9e3ed; border: 1px solid #f1d8e4; border-radius: 20px;
    padding: 30px; display: grid; grid-template-columns: 1fr 1.2fr; gap: 30px; align-items: start; }
.booking form { background: white; border: 1px solid #eddbe3; border-radius: 12px; padding: 22px; display: grid; gap: 12px; }
.booking form h3 { font-size: 20px; }
.booking form h4 { margin: 8px 0 0; color: #874363; border-bottom: 1px solid #eddbe3; padding-bottom: 5px; }
textarea { resize: vertical; }
#doctor-note { color: #745a67; font-size: 13px; }
select:disabled { opacity: .65; }
label { display: grid; gap: 4px; font-size: 14px; }
input, select, textarea { background: #fffafd; border: 1px solid #dfc5d2; border-radius: 6px;
    padding: 9px; color: inherit; width: 100%; min-width: 0; }
input:focus, select:focus, textarea:focus { outline: 2px solid #bd7196; }
.notice { background: #e8f4e8; color: #285d38; padding: 10px; border-radius: 6px; }
.notice.error { background: #fce2e7; color: #8d2940; }
.table-wrap { overflow-x: auto; border: 1px solid #eddbe3; border-radius: 12px; }
table { width: 100%; border-collapse: collapse; background: white; font-size: 14px; }
th, td { padding: 12px; text-align: left; border-bottom: 1px solid #eddbe3; }
th { background: #f8e4ed; color: #80415f; }
tr:last-child td { border-bottom: 0; }
footer { background: #f8e4ed; padding: 22px 0; }
.foot { display: flex; justify-content: space-between; align-items: center; gap: 15px; font-size: 14px; }
.foot b { color: #963f68; font-size: 20px; }
@media (max-width: 740px) {
    nav { flex-wrap: wrap; padding: 12px 0; gap: 10px; }
    .links { order: 3; width: 100%; gap: 12px; font-size: 13px; }
    .hero, .booking, .services { grid-template-columns: 1fr; }
    .hero, .booking { padding: 22px; gap: 20px; }
    .facts div { flex-direction: column; gap: 2px; text-align: center; }
    .facts span { font-size: 12px; }
    .secondary { margin-left: 0; display: block; }
    .foot { flex-wrap: wrap; }
    html { scroll-padding-top: 120px; }
}
'''


# Administratora skati izmanto to pašu CSS kā publiskā vietne.
def admin_layout(content):
    return f'''<!DOCTYPE html><html lang="lv"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Pink Paws | Administrācija</title><style>{CSS}</style></head>
    <body><header><nav class="wrap"><a class="logo" href="/">Pink Paws</a>
    <a href="/">Uz sākumlapu</a></nav></header>
    <main class="wrap admin-main">{content}</main>
    <footer><div class="wrap foot"><b>Pink Paws</b>
    <span>Veterinārā klīnika · Administrācija</span></div></footer></body></html>'''


def login_page(message=''):
    notice = f'<p class="notice error">{e(message)}</p>' if message else ''
    return admin_layout(f'''<section class="card login-card">
    <h2>Administratora pieslēgšanās</h2>
    <p class="subtitle">Šī sadaļa paredzēta tikai klīnikas administratoram.</p>
    {notice}<form action="/login" method="post">
    <label>Lietotājvārds<input name="username" autocomplete="username" required></label>
    <label>Parole<input type="password" name="password" autocomplete="current-password" required></label>
    <button class="button">Pieslēgties</button></form></section>''')


def admin_page(db, csrf, message=''):
    visits = read_visits(db)
    pets = db.execute('''SELECT d.vards, d.svars, s.nosaukums AS species,
        s.skirne AS breed FROM Dzivnieki d LEFT JOIN Suga s
        ON d.id_suga = s.id_suga ORDER BY d.vards''').fetchall()
    rows = ''.join(f'''<tr><td>{e(v['vizit_datums'])}</td><td>{e(v['pet'])}</td>
        <td>{e(v['owner'])}<br><small>{e(v['talrunis'])}<br>{e(v['epasts'])}</small></td>
        <td>{e(v['service'])}</td><td>{e(v['doctor'])}</td><td>{e(v['statuss'])}</td>
        <td><form action="/delete" method="post" onsubmit="return confirm('Vai tiešām dzēst šo vizīti?')">
        <input type="hidden" name="id" value="{e(v['id_vizit'])}">
        <input type="hidden" name="csrf" value="{e(csrf)}">
        <button class="button small danger">Dzēst</button></form></td></tr>''' for v in visits)
    pet_cards = ''.join(f'''<article class="card"><h3>{e(p['vards'])}</h3>
        <p>{e(p['species'])} · {e(p['breed'])}</p><small>Svars: {e(p['svars'])} kg</small></article>''' for p in pets)
    notice = f'<p class="notice">{e(message)}</p>' if message else ''
    return admin_layout(f'''<section class="admin-heading"><div><h2>Administratora panelis</h2>
    <p class="subtitle">Klientu vizīšu pārvaldība</p></div>
    <form action="/logout" method="post"><input type="hidden" name="csrf" value="{e(csrf)}">
    <button class="button small">Izrakstīties</button></form></section>
    <section><h2>Klientu vizītes ({len(visits)})</h2>{notice}
    <p class="subtitle">Dzēšot vizīti, īpašnieka un mājdzīvnieka dati paliek datubāzē.</p>
    <div class="table-wrap"><table><thead><tr><th>Datums</th><th>Mājdzīvnieks</th>
    <th>Īpašnieks un kontakti</th><th>Pakalpojums</th><th>Veterinārārsts</th>
    <th>Statuss</th><th>Darbība</th></tr></thead><tbody>
    {rows or '<tr><td colspan="7">Vizīšu vēl nav.</td></tr>'}</tbody></table></div></section>
    <section><h2>Mūsu pacienti</h2><div class="grid people">{pet_cards or '<p>Nav pacientu.</p>'}</div></section>''')


CSS += """
.admin-main { padding-top: 32px; min-height: 75vh; }
.login-card { max-width: 430px; margin: 20px auto; padding: 28px; }
.login-card form { display: grid; gap: 15px; }
.admin-heading { display: flex; justify-content: space-between; align-items: center; gap: 15px; }
.danger { background: #a54b61; }
.danger:hover { background: #85364b; }
"""


class Site(BaseHTTPRequestHandler):
    def session(self):
        # Sīkdatnē ir nejaušs sesijas ID, nevis administratora parole.
        try:
            cookie = SimpleCookie(self.headers.get('Cookie', ''))
            token = cookie['pink_admin'].value if 'pink_admin' in cookie else ''
        except CookieError:
            return '', None
        now = time.monotonic()
        for key in list(SESSIONS):
            if SESSIONS[key]['expires'] <= now:
                del SESSIONS[key]
        return token, SESSIONS.get(token)

    def send_html(self, content, status=200):
        data = content.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location, cookie=None):
        self.send_response(303)
        self.send_header('Location', location)
        self.send_header('Cache-Control', 'no-store')
        if cookie is not None:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()

    def send_page(self, message='', error=False):
        db = connect()
        try:
            self.send_html(page(db, message, error), 400 if error else 200)
        finally:
            db.close()

    def valid_host(self):
        # Serveris paredzēts tikai lokālai lietošanai.
        if self.headers.get('Host') != '127.0.0.1:8000':
            self.send_error(403)
            return False
        return True

    def do_GET(self):
        if not self.valid_host():
            return
        url = urlparse(self.path)
        if url.path == '/':
            self.send_page('Vizīte veiksmīgi saglabāta!' if url.query == 'booked=1' else '')
        elif url.path == '/admin':
            _, session = self.session()
            if not session:
                self.send_html(login_page())
                return
            db = connect()
            try:
                message = 'Vizīte dzēsta.' if url.query == 'deleted=1' else ''
                self.send_html(admin_page(db, session['csrf'], message))
            finally:
                db.close()
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.valid_host():
            return
        origin = self.headers.get('Origin')
        if origin and origin != 'http://127.0.0.1:8000':
            self.send_error(403)
            return
        if self.path not in ('/book', '/login', '/delete', '/logout'):
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 32768:
                raise ValueError()
            form = parse_qs(self.rfile.read(length).decode('utf-8'))
        except (ValueError, UnicodeError):
            self.send_error(400)
            return

        if self.path == '/login':
            username = form.get('username', [''])[0]
            password = form.get('password', [''])[0]
            if username != ADMIN_LOGIN or not secrets.compare_digest(
                    password.encode('utf-8'), ADMIN_PASSWORD.encode('utf-8')):
                time.sleep(0.7)
                self.send_html(login_page('Nepareizs lietotājvārds vai parole.'), 401)
                return
            old_token, _ = self.session()
            SESSIONS.pop(old_token, None)
            token = secrets.token_urlsafe(32)
            SESSIONS[token] = {'expires': time.monotonic() + SESSION_SECONDS,
                               'csrf': secrets.token_urlsafe(32)}
            self.redirect('/admin', f'pink_admin={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_SECONDS}')
            return

        if self.path in ('/delete', '/logout'):
            # Autorizāciju pārbauda serveris arī tad, ja URL ievada ar roku.
            token, session = self.session()
            csrf = form.get('csrf', [''])[0]
            if not session or not secrets.compare_digest(csrf.encode(), session['csrf'].encode()):
                self.send_html(login_page('Nav atļaujas veikt šo darbību.'), 403)
                return
            if self.path == '/logout':
                del SESSIONS[token]
                self.redirect('/admin', 'pink_admin=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0')
                return
            try:
                visit_id = int(form.get('id', [''])[0])
                db = connect()
                try:
                    with db:
                        result = db.execute('DELETE FROM Vizites WHERE id_vizit = ?', (visit_id,))
                        if result.rowcount != 1:
                            raise ValueError('Vizīte nav atrasta.')
                finally:
                    db.close()
            except (ValueError, sqlite3.Error, OverflowError):
                self.send_html(admin_layout('<p class="notice error">Neizdevās dzēst vizīti.</p><a href="/admin">Atgriezties</a>'), 400)
                return
            self.redirect('/admin?deleted=1')
            return

        try:
            db = connect()
            try:
                book_visit(db, form)
            finally:
                db.close()
        except (ValueError, KeyError, IndexError, sqlite3.Error, OverflowError) as err:
            print('Saglabāšanas kļūda:', type(err).__name__)
            message = 'Neizdevās saglabāt vizīti. Pārbaudiet ievadītos datus un datumu.'
            if str(err) == 'Izvēlētais veterinārārsts neatbilst pakalpojumam.':
                message = str(err)
            self.send_page(message, True)
            return
        self.redirect('/?booked=1#booking')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Pink Paws — veterinārās klīnikas vietne')
    parser.add_argument('--db', type=Path, default=DB_PATH, help='Ceļš uz veterinar.db')
    DB_PATH = parser.parse_args().db
    try:
        db = connect()
        try:
            read_data(db)  # Pirms palaišanas pārbaudām datubāzes struktūru.
            read_visits(db)
            db.execute("SELECT id_ipasnieks, vards, uzvards, talrunis, epasts FROM Ipasnieki LIMIT 0")
        finally:
            db.close()
        server = HTTPServer(('127.0.0.1', 8000), Site)
    except (sqlite3.Error, OSError) as err:
        print('Neizdevās palaist vietni:', err)
        print('Ceļš uz datubāzi:', DB_PATH.resolve())
        print('Novietojiet veterinar.db blakus kodam vai izmantojiet --db "ceļš uz datubāzi".')
    else:
        print('Vietne ir atvērta: http://127.0.0.1:8000 (Ctrl+C, lai apturētu)')
        webbrowser.open('http://127.0.0.1:8000')
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
