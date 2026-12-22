'use strict';

// Mot affiché pour chaque statut de poste. La forme et la couleur qui vont avec
// sont dans styles.css (.forme-<statut>, .statut-<statut>) et dans les tracés
// d'index.html ; les seuils sont ceux de balise/scoring, rien n'est requalifié ici.
const STATUTS = {
  alerte: 'Alerte',
  a_surveiller: 'À surveiller',
  conforme: 'Conforme',
  efficient: 'Efficient',
  donnee_absente: 'Donnée indisponible',
};
const FORMES = ['alerte', 'a_surveiller', 'conforme', 'efficient'];
// Seuls ces deux statuts allument l'orange : le poste dépasse la norme.
const AU_DESSUS = new Set(['alerte', 'a_surveiller']);

// Repères de l'échelle du score, repris de balise/scoring (_verdict).
const SEUIL_VIGILANCE = 45;
const SEUIL_EFFICACE = 70;

// Libellés courts de la grille par exercice (mêmes mots que la couverture du PDF).
const LIBELLES_COURTS = {
  charges_de_fonctionnement: 'Fonctionnement',
  charges_de_personnel: 'Personnel',
  achats_et_charges_externes: 'Achats externes',
  depenses_d_equipement: 'Équipement',
  encours_de_dette: 'Dette',
  subventions_associations: 'Associations',
  entretien: 'Entretien',
};

const LOADING_LABELS = [
  'Résolution de la commune (INSEE)',
  'Collecte des comptes publics (OFGL)',
  "Constitution du groupe de comparaison",
  'Calcul des écarts et du score',
];

const screens = {
  input: document.getElementById('screen-input'),
  loading: document.getElementById('screen-loading'),
  report: document.getElementById('screen-report'),
  classement: document.getElementById('screen-classement'),
};

let lastReport = null;
let lastHistory = null;
let lastCompareTo = [];
let loadingTimer = null;

function showScreen(name) {
  Object.entries(screens).forEach(([key, el]) => el.classList.toggle('hidden', key !== name));
  // On repart du haut, et le titre reçoit le focus : la navigation au clavier et
  // les lecteurs d'écran suivent le changement d'écran.
  window.scrollTo(0, 0);
  screens[name].querySelector('h1')?.focus({ preventScroll: true });
}

function nombre(v, options) {
  // L'espace fine insécable de toLocaleString n'existe pas dans Archivo.
  return v.toLocaleString('fr-FR', options).replace(/\u202f/g, '\u00a0').replace('-', '−');
}

function absent(v) {
  return v === null || v === undefined;
}

function fmtEur(v) {
  if (absent(v)) return 'n/d';
  return nombre(Math.round(v)) + '\u00a0€';
}

function fmtPct(v) {
  if (absent(v)) return 'n/d';
  const pct = Math.round(v * 100);
  return (pct >= 0 ? '+' : '−') + nombre(Math.abs(pct)) + '\u00a0%';
}

function fmtPop(v) {
  if (absent(v)) return 'n/d';
  return nombre(Math.round(v)) + '\u00a0hab.';
}

function fmtDate(iso) {
  try {
    return new Date(iso).toLocaleDateString('fr-FR');
  } catch {
    return iso || '';
  }
}

function buildFreshnessLine(freshness) {
  if (!freshness) return '';
  const parts = [
    freshness.ofgl && `comptes OFGL récupérés le ${fmtDate(freshness.ofgl)}`,
    freshness.decp_marches && `marchés DECP\u00a0récupérés le ${fmtDate(freshness.decp_marches)}`,
    freshness.decp_entretien && `poste "Entretien" récupéré le ${fmtDate(freshness.decp_entretien)}`,
  ].filter(Boolean);
  return parts.length ? `Fraîcheur des données : ${parts.join(', ')}.` : '';
}

function escapeHtml(str) {
  const div = document.createElement('div');
  div.textContent = str == null ? '' : String(str);
  return div.innerHTML;
}

/** Réponse de l'API. Pendant un redémarrage du serveur, l'hébergeur répond à sa
 *  place par une page HTML : on l'annonce clairement. */
async function lireJson(res) {
  try {
    return await res.json();
  } catch {
    throw new Error('Le serveur ne répond pas pour le moment. Réessayez dans une minute.');
  }
}

/** Apostrophe typographique et espaces insécables, à l'affichage seulement
 *  (la donnée n'est pas modifiée). */
function typo(str) {
  return str == null ? '' : String(str)
    .replace(/(\p{L})'(?=\p{L})/gu, '$1’')
    .replace(/(\d) (?=\d{3}(?!\d))/g, '$1\u00a0')
    .replace(/ (?=[:;?!%»])/g, '\u00a0')
    .replace(/« /g, '«\u00a0');
}

function texte(str) {
  return escapeHtml(typo(str));
}

function setNote(id, contenu) {
  const el = document.getElementById(id);
  el.textContent = typo(contenu || '');
  el.classList.toggle('hidden', !contenu);
}

function formeHtml(statut) {
  // Donnée absente : pas de forme, l'emplacement reste vide pour garder l'alignement.
  if (!FORMES.includes(statut)) return '<span class="forme"></span>';
  return `<svg class="forme forme-${statut}" aria-hidden="true"><use href="#forme-${statut}"></use></svg>`;
}

function statutHtml(statut) {
  const cle = STATUTS[statut] ? statut : 'donnee_absente';
  return `<span class="statut statut-${cle}">${STATUTS[cle]}</span>`;
}

// ---- Écran de saisie ----

document.getElementById('form-analyse').addEventListener('submit', (e) => {
  e.preventDefault();
  const ville = document.getElementById('input-ville').value.trim();
  const cp = document.getElementById('input-cp').value.trim();
  const annee = document.getElementById('input-annee').value.trim();
  const errorEl = document.getElementById('input-error');
  errorEl.classList.add('hidden');
  if (!ville || !cp) return;
  runAnalyse(ville, cp, annee, readCompareRows());
});

// ---- Groupe de comparaison choisi manuellement ----

document.getElementById('btn-toggle-compare').addEventListener('click', () => {
  const section = document.getElementById('compare-section');
  section.classList.toggle('hidden');
  document.getElementById('btn-toggle-compare').setAttribute('aria-expanded', String(!section.classList.contains('hidden')));
  if (!section.classList.contains('hidden') && !document.getElementById('compare-rows').children.length) {
    addCompareRow();
    addCompareRow();
  }
});

document.getElementById('btn-add-compare-row').addEventListener('click', () => {
  addCompareRow().querySelector('.compare-nom').focus();
});

function addCompareRow(nom, cp) {
  const row = document.createElement('div');
  row.className = 'compare-row';
  row.innerHTML = `
    <input class="saisie compare-nom" placeholder="Commune" aria-label="Commune de comparaison" autocomplete="off" value="${nom ? escapeHtml(nom) : ''}">
    <input class="saisie chiffres compare-cp" placeholder="Code postal" aria-label="Code postal de la commune de comparaison" inputmode="numeric" autocomplete="off" value="${cp ? escapeHtml(cp) : ''}">
    <button type="button" class="retirer" aria-label="Retirer cette commune">×</button>
  `;
  row.querySelector('.retirer').addEventListener('click', () => {
    row.remove();
    document.getElementById('btn-add-compare-row').focus();
  });
  document.getElementById('compare-rows').appendChild(row);
  return row;
}

function readCompareRows() {
  return Array.from(document.querySelectorAll('#compare-rows .compare-row'))
    .map((row) => [row.querySelector('.compare-nom').value.trim(), row.querySelector('.compare-cp').value.trim()])
    .filter(([nom, cp]) => nom && cp);
}

function buildAuditUrl(base, ville, cp, annee, compareTo) {
  let url = `${base}?commune=${encodeURIComponent(ville)}&code_postal=${encodeURIComponent(cp)}`;
  if (annee) url += `&exercice=${encodeURIComponent(annee)}`;
  (compareTo || []).forEach(([nom, compareCp]) => {
    url += `&compare_commune=${encodeURIComponent(nom)}&compare_code_postal=${encodeURIComponent(compareCp)}`;
  });
  return url;
}

// ---- Écran de chargement ----

function startLoadingAnimation(ville, cp) {
  document.querySelector('#screen-loading h1').textContent = 'Analyse en cours';
  document.getElementById('loading-subtitle').textContent = `${typo(ville)}, ${cp}`;
  document.getElementById('loading-error').classList.add('hidden');
  document.getElementById('btn-retry').classList.add('hidden');
  document.getElementById('loading-bar').parentElement.classList.remove('hidden');
  const stepsEl = document.getElementById('loading-steps');
  stepsEl.innerHTML = LOADING_LABELS.map((label) => `<li class="etape">${texte(label)}</li>`).join('');

  let step = 0;
  const render = () => {
    document.getElementById('loading-bar').style.width = `${(step / LOADING_LABELS.length) * 100}%`;
    stepsEl.querySelectorAll('.etape').forEach((el, i) => {
      el.classList.toggle('faite', i < step);
      el.classList.toggle('en-cours', i === step);
    });
  };
  render();
  loadingTimer = setInterval(() => {
    if (step < LOADING_LABELS.length - 1) {
      step += 1;
      render();
    }
  }, 700);
}

function stopLoadingAnimation() {
  if (loadingTimer) {
    clearInterval(loadingTimer);
    loadingTimer = null;
  }
}

// ---- Lancement de l'analyse ----

async function runAnalyse(ville, cp, annee, compareTo) {
  showScreen('loading');
  startLoadingAnimation(ville, cp);
  try {
    const url = buildAuditUrl('/api/audit', ville, cp, annee, compareTo);
    const res = await fetch(url);
    const data = await lireJson(res);
    if (!res.ok) {
      throw new Error(data.error || `Erreur ${res.status}`);
    }
    stopLoadingAnimation();
    document.getElementById('loading-bar').style.width = '100%';
    lastReport = data;
    lastHistory = null;
    lastCompareTo = compareTo || [];
    resetEvolutionSection();
    renderReport(data);
    showScreen('report');
  } catch (err) {
    stopLoadingAnimation();
    document.querySelector('#screen-loading h1').textContent = 'Analyse interrompue';
    document.getElementById('loading-steps').innerHTML = '';
    document.getElementById('loading-bar').parentElement.classList.add('hidden');
    const errorEl = document.getElementById('loading-error');
    errorEl.textContent = typo(err.message);
    errorEl.classList.remove('hidden');
    const retryEl = document.getElementById('btn-retry');
    retryEl.classList.remove('hidden');
    retryEl.focus();
  }
}

document.getElementById('btn-reset').addEventListener('click', () => {
  showScreen('input');
});

document.getElementById('btn-change-annee').addEventListener('click', async () => {
  if (!lastReport) return;
  const commune = lastReport.commune;
  const cp = commune.codes_postaux[0] || '';
  const yearRaw = document.getElementById('input-change-annee').value.trim();
  const errorEl = document.getElementById('annee-error');
  errorEl.classList.add('hidden');
  const btn = document.getElementById('btn-change-annee');
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = 'Chargement…';
  try {
    const url = buildAuditUrl('/api/audit', commune.nom, cp, yearRaw, lastCompareTo);
    const res = await fetch(url);
    const data = await lireJson(res);
    if (!res.ok) throw new Error(data.error || `Erreur ${res.status}`);
    lastReport = data;
    lastHistory = null;
    resetEvolutionSection();
    renderReport(data);
  } catch (err) {
    errorEl.textContent = `Pas de données pour cette année : ${typo(err.message)}`;
    errorEl.classList.remove('hidden');
  } finally {
    btn.disabled = false;
    btn.textContent = originalLabel;
  }
});

document.getElementById('btn-retry').addEventListener('click', () => {
  showScreen('input');
});

// ---- Barres et répartition du groupe ----

/** Étendue commune aux barres des postes, en multiples de la médiane. Le repère
 *  tombe ainsi au même endroit sur chaque ligne. Bornée à 3 : au-delà, la barre
 *  est coupée d'un trait (le chiffre exact reste écrit à côté). */
function etendueBarres(categories) {
  const ratios = categories
    .filter((c) => c.in_score !== false && c.peer_median_par_habitant > 0 && !absent(c.commune_par_habitant))
    .map((c) => c.commune_par_habitant / c.peer_median_par_habitant);
  return Math.min(3, Math.max(2, ...ratios.map((r) => r * 1.04)));
}

/** Une barre bleu nuit, un repère fin à la norme. La partie qui la dépasse ne
 *  passe en orange que si `depasse` est vrai (poste à surveiller ou en alerte). */
function barreHtml(valeur, norme, depasse, etendue) {
  if (absent(valeur) || absent(norme) || norme <= 0) return '<div class="barre" aria-hidden="true"></div>';
  const ratio = Math.max(0, valeur / norme);
  const place = (r) => ((Math.min(r, etendue) / etendue) * 100).toFixed(2);
  const base = depasse ? Math.min(ratio, 1) : ratio;
  return `<div class="barre" aria-hidden="true">
    <span class="barre-base" style="width:${place(base)}%"></span>
    ${depasse && ratio > 1 ? `<span class="barre-depassement" style="left:${place(1)}%; width:${(place(ratio) - place(1)).toFixed(2)}%"></span>` : ''}
    <span class="barre-repere" style="left:${place(1)}%"></span>
    ${ratio > etendue ? '<span class="barre-coupe"></span>' : ''}
  </div>`;
}

function repartitionHtml(peerValues, communeValue, depasse, nbCommunes) {
  const compte = `${nombre(nbCommunes)} commune${nbCommunes > 1 ? 's' : ''} comparée${nbCommunes > 1 ? 's' : ''}`;
  if (!peerValues || peerValues.length === 0 || absent(communeValue)) return `<p>${compte}</p>`;
  const width = 400;
  const height = 72;
  const allValues = peerValues.concat([communeValue]);
  const min = Math.min(...allValues);
  const max = Math.max(...allValues);
  const span = (max - min) || 1;
  const bins = 28;
  const counts = new Array(bins).fill(0);
  peerValues.forEach((v) => {
    let idx = Math.floor(((v - min) / span) * bins);
    if (idx >= bins) idx = bins - 1;
    if (idx < 0) idx = 0;
    counts[idx] += 1;
  });
  const maxCount = Math.max(...counts, 1);
  const barW = width / bins;
  const bars = counts.map((c, i) => {
    const h = (c / maxCount) * (height - 10);
    return `<rect x="${(i * barW).toFixed(2)}" y="${(height - h).toFixed(2)}" width="${(barW - 1).toFixed(2)}" height="${h.toFixed(2)}"></rect>`;
  }).join('');
  const markerX = Math.min(width - 1, Math.max(1, ((communeValue - min) / span) * width)).toFixed(2);
  return `<details class="repartition">
    <summary>${compte}</summary>
    <svg class="histogramme" viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" role="img" aria-label="Répartition des communes comparées">${bars}<line x1="${markerX}" y1="0" x2="${markerX}" y2="${height}"${depasse ? ' class="depasse"' : ''}></line></svg>
    <p class="repartition-legende">Répartition du groupe, de la valeur la plus basse à la plus haute. Le trait marque cette commune.</p>
  </details>`;
}

// ---- Rendu du rapport ----

/** Taille du nom de la commune : elle dépend de sa longueur et de son plus long morceau insécable. */
function ajusterTitre(el, nom) {
  const segments = nom.split(/(?<=[-\s])/).map((s) => s.trim().length);
  el.style.setProperty('--segment', Math.max(6, ...segments));
  el.style.setProperty('--taille', nom.length <= 12 ? '100px' : (nom.length <= 20 ? '76px' : '58px'));
}

function echelleHtml(score) {
  const zones = [
    { mot: 'Alerte', plage: `moins de ${SEUIL_VIGILANCE}`, largeur: SEUIL_VIGILANCE },
    { mot: 'Vigilance', plage: `${SEUIL_VIGILANCE} à ${SEUIL_EFFICACE - 1}`, largeur: SEUIL_EFFICACE - SEUIL_VIGILANCE },
    { mot: 'Efficace', plage: `${SEUIL_EFFICACE} et plus`, largeur: 100 - SEUIL_EFFICACE },
  ];
  return `<div class="echelle-piste">
      <span class="echelle-valeur" style="width:${Math.max(0, Math.min(100, score.global))}%"></span>
      <span class="echelle-coupe" style="left:${SEUIL_VIGILANCE}%"></span>
      <span class="echelle-coupe" style="left:${SEUIL_EFFICACE}%"></span>
    </div>
    <div class="echelle-mots">${zones.map((z) => `<span style="width:${z.largeur}%"${z.mot === score.verdict ? ' class="actif"' : ''}><b>${z.mot}</b>${z.plage}</span>`).join('')}</div>`;
}

function posteHtml(c, etendue) {
  const depasse = AU_DESSUS.has(c.qualification);
  const horsScore = c.in_score === false;
  const sansEcart = absent(c.delta_pct);
  const ecart = fmtPct(c.delta_pct);
  // Un montant DECP aberrant peut donner un écart à cinq chiffres : corps réduit.
  const tailleEcart = sansEcart ? ' absent' : (ecart.length > 7 ? ' long' : '');
  const horsEchelle = c.peer_median_par_habitant > 0 && c.commune_par_habitant / c.peer_median_par_habitant > etendue;
  return `
    <li class="poste">
      <div class="poste-nom">
        ${formeHtml(c.qualification)}
        <div>
          <h3 class="poste-titre">${texte(c.label)}</h3>
          <p>${statutHtml(c.qualification)}${horsScore ? '<span class="statut hors-score">Hors score</span>' : ''}</p>
        </div>
      </div>
      ${barreHtml(c.commune_par_habitant, c.peer_median_par_habitant, depasse, etendue)}
      <p class="poste-valeur chiffres"><span class="etiquette">Cette commune</span>${fmtEur(c.commune_par_habitant)}<span class="sr"> par habitant</span></p>
      <p class="poste-valeur poste-valeur-groupe chiffres"><span class="etiquette">Médiane du groupe</span>${fmtEur(c.peer_median_par_habitant)}<span class="sr"> par habitant, médiane du groupe</span></p>
      <p class="poste-valeur poste-ecart chiffres${depasse ? ' depasse' : ''}${tailleEcart}">${ecart}<span class="sr"> d’écart</span></p>
      <div class="poste-suite">
        ${horsEchelle ? '<p>Barre coupée : l’écart dépasse l’échelle du graphique.</p>' : ''}
        ${horsScore ? '<p>Affiché à titre d’information, n’entre pas dans le score. Source différente des 6 autres postes : cumul des marchés publics DECP\u00a0notifiés (voirie, espaces verts, bâtiments, nettoyage), pas une dépense annuelle. Donnée absente pour plus de la moitié des communes, et montants déclarés souvent égaux au plafond d’un accord-cadre, voire erronés.</p>' : ''}
        ${repartitionHtml(c.peer_values, c.commune_par_habitant, depasse, c.peer_count)}
      </div>
    </li>`;
}

function renderReport(data) {
  const { commune, score, categories, marches_notables: marches } = data;

  const titreEl = document.getElementById('report-ville');
  titreEl.textContent = typo(commune.nom);
  ajusterTitre(titreEl, commune.nom);
  document.getElementById('report-cp').textContent = commune.codes_postaux[0] || '';
  const pluriel = data.peer_group_size > 1 ? 's' : '';
  const exercice = data.exercice ? ` (exercice ${data.exercice})` : '';
  document.getElementById('btn-peer-list').textContent = data.custom_peer_group
    ? `${nombre(data.peer_group_size)} commune${pluriel} choisie${pluriel}${exercice}`
    // Groupe de comparaison NATIONAL (toutes régions) : ne pas accoler la
    // région de la commune, qui laissait croire à un groupe régional.
    : typo(`${nombre(data.peer_group_size)} communes de la même strate en France, ${data.strate_label}${exercice}`);
  setNote('peer-group-note', data.custom_compare_note || data.peer_group_note);
  setNote('context-note', data.context_note);
  setNote('ranking-exclusion-note', data.ranking_exclusion_note && `Hors classement national : ${data.ranking_exclusion_note}`);
  document.getElementById('report-date').textContent = `Analyse du ${fmtDate(data.generated_at)}`;
  document.getElementById('input-change-annee').value = data.exercice || '';
  document.getElementById('annee-error').classList.add('hidden');

  const scoreEl = document.getElementById('score-value');
  scoreEl.textContent = score.global;
  scoreEl.classList.toggle('trois', String(score.global).length > 2);
  document.getElementById('score-label').textContent = score.verdict;
  document.getElementById('score-echelle').innerHTML = echelleHtml(score);
  document.getElementById('score-summary').textContent = typo(buildSummary(data));
  document.getElementById('sub-scores').innerHTML = subScoresHtml(data);

  // Du plus gros dépassement au plus petit ; les postes sans donnée à la fin.
  const etendue = etendueBarres(categories);
  document.getElementById('categories-list').innerHTML = [...categories]
    .sort((a, b) => absent(a.delta_pct) - absent(b.delta_pct) || (b.delta_pct || 0) - (a.delta_pct || 0))
    .map((c) => posteHtml(c, etendue))
    .join('');

  renderMarkets(marches);
  setNote('decp-coverage-note', data.decp_coverage_note);
  document.getElementById('data-freshness').textContent = buildFreshnessLine(data.data_freshness);
  renderDemographie(data.demographie);
  renderHealth(data.sante_financiere);

  const scored = categories.filter((c) => c.in_score !== false);
  const forts = scored.filter((c) => c.qualification === 'efficient' || (c.qualification === 'conforme' && (c.delta_pct || 0) <= 0));
  const vigilance = scored.filter((c) => AU_DESSUS.has(c.qualification));
  const pointHtml = (c, fin) => `<li>${formeHtml(c.qualification)}<div>${texte(c.label)} : <span class="chiffres">${fmtPct(c.delta_pct)}</span> par rapport à la médiane du groupe${fin}.${statutHtml(c.qualification)}</div></li>`;

  document.getElementById('points-forts').innerHTML = forts.length
    ? forts.map((c) => pointHtml(c, '')).join('')
    : '<li>Aucun poste nettement en dessous de la médiane du groupe cette année.</li>';
  document.getElementById('points-vigilance').innerHTML = vigilance.length
    ? vigilance.map((c) => pointHtml(c, ', à examiner')).join('')
    : '<li>Aucun poste de dépense significativement au-dessus de la médiane du groupe.</li>';
}

function renderMarkets(marches) {
  document.getElementById('marches-count').textContent = String(marches.length);
  document.getElementById('marches-section').style.display = marches.length ? '' : 'none';
  document.getElementById('marches-list').innerHTML = marches.map((m) => {
    const titulaires = (m.titulaires && m.titulaires.length) ? m.titulaires.join(', ') : 'Titulaire non renseigné';
    const reperes = [m.reference && `Réf. ${m.reference}`, m.date_notification && fmtDate(m.date_notification), m.lot_count > 1 && `${m.lot_count} lots`].filter(Boolean).join(', ');
    // Pas d'orange ici : un montant de cette taille est probablement une erreur
    // de saisie de la source, pas une dépense au-dessus de la norme.
    const inhabituel = !!m.montant_exceptionnel;
    return `
    <article class="marche${inhabituel ? ' inhabituel' : ''}">
      <h3 class="marche-objet">${texte(m.objet || 'Marché sans objet renseigné')}</h3>
      <div class="marche-bas">
        <p class="marche-detail">${texte(titulaires)}${reperes ? `<br>${texte(reperes)}` : ''}</p>
        <p class="marche-montant chiffres">${fmtEur(m.montant)}</p>
      </div>
      ${inhabituel ? '<p class="marche-alerte"><strong>Montant exceptionnel</strong>, supérieur au budget de fonctionnement annuel de la commune. Probablement une anomalie de saisie de la source, à vérifier avant d’être pris au pied de la lettre.</p>' : ''}
    </article>`;
  }).join('');
}

function renderDemographie(demographie) {
  const section = document.getElementById('demographie-section');
  if (!demographie || !demographie.brackets || !demographie.brackets.length) {
    section.style.display = 'none';
    return;
  }
  section.style.display = '';
  document.getElementById('demographie-millesime').textContent = `Recensement ${demographie.millesime}`;

  const total = demographie.population_totale || 1;
  const maxPop = Math.max(...demographie.brackets.map((b) => b.population));
  document.getElementById('demographie-chart').innerHTML = demographie.brackets.map((b) => {
    const pct = (b.population / total) * 100;
    const width = maxPop ? (b.population / maxPop) * 100 : 0;
    return `
      <div class="age">
        <span class="age-nom">${texte(b.label)}</span>
        <div class="age-piste" aria-hidden="true"><div class="age-barre" style="width:${width}%"></div></div>
        <span class="age-valeur chiffres">${fmtPop(b.population)} <span>${pct.toFixed(0)}\u00a0%</span></span>
      </div>`;
  }).join('');
}

function fmtTaux(v) {
  return absent(v) ? 'n/d' : `${nombre(v * 100, { maximumFractionDigits: 1 })}\u00a0%`;
}

function fmtAnnees(v) {
  return absent(v) ? 'n/d' : `${nombre(v, { maximumFractionDigits: 1 })}\u00a0an${v >= 2 ? 's' : ''}`;
}

function subScoresHtml(data) {
  const s = data.score || {};
  if (s.depenses === undefined) return '';  // rapport calculé avant l'introduction des sous-scores
  const poids = Math.round((s.poids_sante_financiere ?? 0.5) * 100);
  const sante = s.sante_financiere;
  const noteHtml = (v) => absent(v) ? 'n/d' : `${v}<span>/100</span>`;
  return `
    <div>
      <p class="sous-score-nom">Niveau de dépense</p>
      <p class="sous-score-note chiffres">${noteHtml(s.depenses)}</p>
      <p class="sous-score-detail">6 postes comparés aux communes similaires (${100 - poids}\u00a0% du score)</p>
    </div>
    <div>
      <p class="sous-score-nom">Santé financière</p>
      <p class="sous-score-note chiffres">${noteHtml(sante)}</p>
      <p class="sous-score-detail">${absent(sante) ? 'Données OFGL indisponibles : le score repose sur le niveau de dépense seul' : `Épargne et endettement (${poids}\u00a0% du score)`}</p>
    </div>`;
}

function valeursHtml(lignes) {
  return `<dl class="carte-valeurs">${lignes.map(([nom, valeur]) => `<div><dt>${nom}</dt><dd class="chiffres">${valeur}</dd></div>`).join('')}</dl>`;
}

function renderHealth(h) {
  const section = document.getElementById('health-section');
  if (!h) {
    section.style.display = 'none';
    return;
  }
  section.style.display = '';
  const plafond = h.plafond_desendettement_annees || 12;
  const annees = h.capacite_desendettement_annees;

  // Taux d'épargne : le statut est écrit sans forme. Ici c'est une valeur BASSE
  // qui alerte, un triangle vers le haut se lirait à l'envers (même raison que
  // pour le score global) ; et rien ne « dépasse », donc pas d'orange.
  const statutTaux = STATUTS[h.taux_epargne_qualification] || STATUTS.donnee_absente;
  const medianeTaux = h.peer_taux_epargne_median;
  const etendueTaux = medianeTaux > 0 ? Math.min(3, Math.max(2, ((h.taux_epargne_brute || 0) / medianeTaux) * 1.04)) : 2;

  // Capacité de désendettement : jauge de 0 à 2 fois le plafond national, repère au plafond.
  const anneesJauge = h.epargne_brute_negative ? plafond * 2.01 : annees;
  const statutDette = STATUTS[h.desendettement_qualification] ? h.desendettement_qualification : 'donnee_absente';

  document.getElementById('health-list').innerHTML = `
    <article class="carte">
      <h3 class="carte-titre">Taux d’épargne brute</h3>
      <div class="carte-ligne">
        <p class="carte-chiffre chiffres">${fmtTaux(h.taux_epargne_brute)}</p>
        <p class="carte-statut"><span class="statut statut-mot">${statutTaux}</span></p>
      </div>
      <p class="carte-texte">Part des recettes de fonctionnement qui reste une fois les dépenses courantes payées, pour rembourser la dette et investir. Plus c’est haut, mieux c’est.</p>
      ${barreHtml(h.taux_epargne_brute, medianeTaux, false, etendueTaux)}
      <div class="graduation"><b style="left:${(100 / etendueTaux).toFixed(2)}%">médiane ${fmtTaux(medianeTaux)}</b></div>
      ${valeursHtml([
        ['Épargne brute', `${fmtEur(h.epargne_brute_par_habitant)}/hab.`],
        ['Recettes de fonctionnement', `${fmtEur(h.recettes_fonctionnement_par_habitant)}/hab.`],
      ])}
      ${repartitionHtml(h.peer_taux_epargne_values, h.taux_epargne_brute, false, (h.peer_taux_epargne_values || []).length)}
    </article>
    <article class="carte">
      <h3 class="carte-titre">Capacité de désendettement</h3>
      <div class="carte-ligne">
        <p class="carte-chiffre chiffres">${h.epargne_brute_negative ? 'Non soutenable' : fmtAnnees(annees)}</p>
        <p class="carte-statut">${formeHtml(statutDette)}${statutHtml(statutDette)}</p>
      </div>
      <p class="carte-texte">Nombre d’années d’épargne brute qu’il faudrait pour rembourser toute la dette. Plafond national de référence : ${plafond} ans pour les communes de plus de 10 000 habitants (loi de programmation des finances publiques 2018-2022).</p>
      ${h.epargne_brute_negative ? '<p class="carte-texte">Épargne brute nulle ou négative : la commune ne dégage aucune ressource pour rembourser sa dette.</p>' : ''}
      ${barreHtml(anneesJauge, plafond, AU_DESSUS.has(statutDette), 2)}
      <div class="graduation"><span>0 an</span><b style="left:50%">plafond ${plafond} ans</b><span>${plafond * 2} ans et +</span></div>
      ${valeursHtml([
        ['Médiane du groupe', fmtAnnees(h.peer_capacite_desendettement_median)],
        ['Dette', `${fmtEur(h.encours_dette_par_habitant)}/hab.`],
      ])}
    </article>`;
}

function buildSummary(data) {
  const { score } = data;
  const categories = data.categories.filter((c) => c.in_score !== false);
  const vigilance = categories.filter((c) => c.qualification === 'alerte' || c.qualification === 'a_surveiller');
  const efficient = categories.filter((c) => c.qualification === 'efficient');

  const libelles = (liste) => liste.map((c) => c.label.toLowerCase()).join(', ');
  const groupDesc = data.custom_peer_group
    ? (data.peer_group_size > 1 ? `aux ${nombre(data.peer_group_size)} communes choisies` : 'à la commune choisie')
    : `aux ${nombre(data.peer_group_size)} communes de sa strate démographique`;
  let text = `La commune présente un indice d'efficacité budgétaire de ${score.global}/100 (${score.verdict.toLowerCase()}) par rapport ${groupDesc}.`;
  if (vigilance.length) {
    text += ` Les écarts se concentrent sur ${vigilance.length > 1 ? `${vigilance.length} postes` : 'un poste'} au-dessus de la médiane du groupe : ${libelles(vigilance)}.`;
  }
  if (efficient.length) {
    const constat = efficient.length > 1 ? `${efficient.length} postes apparaissent maîtrisés` : 'un poste apparaît maîtrisé';
    // « À l'inverse » n'a de sens qu'après une phrase sur les dépassements.
    const debut = vigilance.length ? "À\u00a0l'inverse" : 'Face à ce groupe';
    text += ` ${debut}, ${constat} : ${libelles(efficient)}.`;
  }
  const h = data.sante_financiere;
  if (h && h.score !== null && h.score !== undefined) {
    if (h.score >= 70) {
      text += ` Sa santé financière est solide (taux d'épargne brute ${fmtTaux(h.taux_epargne_brute)}, dette remboursable en ${fmtAnnees(h.capacite_desendettement_annees)}) : la commune a les moyens de son niveau de dépense.`;
    } else if (h.score < 45) {
      text += h.epargne_brute_negative
        ? ` Sa santé financière est dégradée : épargne brute nulle ou négative.`
        : ` Sa santé financière est dégradée (taux d'épargne brute ${fmtTaux(h.taux_epargne_brute)}, dette remboursable en ${fmtAnnees(h.capacite_desendettement_annees)}).`;
    }
  }
  return text;
}

// ---- Modal : liste des communes comparées ----

// <dialog> natif : le focus reste dans la fenêtre, Échap la ferme, et le focus
// revient ensuite sur le lien qui l'a ouverte.
const fenetreEl = document.getElementById('modal-peers');

document.getElementById('btn-peer-list').addEventListener('click', () => {
  if (!lastReport) return;
  document.getElementById('modal-peers-list').innerHTML = lastReport.peer_communes.map((p) => `
    <li><span>${texte(p.nom || p.code_insee)}</span><span class="pop">${fmtPop(p.population)}</span></li>
  `).join('');
  fenetreEl.showModal();
  document.getElementById('modal-peers-list').scrollTop = 0;
});

document.getElementById('modal-peers-close').addEventListener('click', () => fenetreEl.close());
fenetreEl.addEventListener('click', (e) => {
  if (e.target === fenetreEl) fenetreEl.close();
});

// ---- Évolution multi-années (à la demande) ----

function resetEvolutionSection() {
  document.getElementById('evolution-chart').innerHTML = '';
  document.getElementById('evolution-table-wrap').innerHTML = '';
  document.getElementById('evolution-error').classList.add('hidden');
  document.getElementById('evolution-loading').classList.add('hidden');
}

function renderEvolutionChart(points, width) {
  const height = width < 600 ? 230 : 300;
  const padL = 40;
  const padR = 28;
  const padT = 40;
  const padB = 36;
  const xs = points.map((p) => p.exercice);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const mapX = (x) => padL + padR / 2 + (maxX === minX ? (width - padL - padR) / 2 : ((x - minX) / (maxX - minX)) * (width - padL - 1.5 * padR));
  const mapY = (score) => padT + (1 - score / 100) * (height - padT - padB);

  const gridLines = [0, 50, 100].map((v) => `
    <line class="courbe-grille" x1="${padL}" y1="${mapY(v).toFixed(1)}" x2="${width}" y2="${mapY(v).toFixed(1)}"></line>
    <text x="0" y="${(mapY(v) + 5).toFixed(1)}">${v}</text>
  `).join('');
  const pathD = points.map((p, i) => `${i === 0 ? 'M' : 'L'}${mapX(p.exercice).toFixed(1)},${mapY(p.global_score).toFixed(1)}`).join(' ');
  const dots = points.map((p) => `
    <circle class="courbe-point" cx="${mapX(p.exercice).toFixed(1)}" cy="${mapY(p.global_score).toFixed(1)}" r="7"></circle>
    <text x="${mapX(p.exercice).toFixed(1)}" y="${height - 6}" text-anchor="middle">${p.exercice}</text>
    <text class="courbe-score" x="${mapX(p.exercice).toFixed(1)}" y="${(mapY(p.global_score) - 16).toFixed(1)}" text-anchor="middle">${p.global_score}</text>
  `).join('');
  const lecture = points.map((p) => `${p.exercice} : ${p.global_score} sur 100, ${p.verdict}`).join(' ; ');

  return `<svg class="courbe" viewBox="0 0 ${width} ${height}" role="img" aria-label="Score par exercice. ${escapeHtml(lecture)}.">
    ${gridLines}
    <path class="courbe-trait" d="${pathD}"></path>
    ${dots}
  </svg>`;
}

function renderEvolutionTable(points) {
  if (!points.length) return '';
  const refCategories = points[points.length - 1].categories;
  const lignes = refCategories.map(({ key, label }) => {
    const cellules = points.map((p) => {
      const c = p.categories.find((cat) => cat.key === key);
      const v = c ? c.delta_pct : null;
      if (absent(v)) return '<td class="absent">n/d</td>';
      const statut = c.qualification;
      return `<td${AU_DESSUS.has(statut) ? ' class="depasse"' : ''}>${STATUTS[statut] ? formeHtml(statut) : ''}${fmtPct(v).slice(0, -2)}<span class="pourcent">\u00a0%</span>${STATUTS[statut] ? `<span class="sr"> ${STATUTS[statut]}</span>` : ''}</td>`;
    }).join('');
    const precision = key === 'entretien' ? '<small>hors score, cumul de marchés</small>' : '';
    return `<tr><th scope="row">${texte(LIBELLES_COURTS[key] || label)}${precision}</th>${cellules}</tr>`;
  }).join('');
  return `<div class="grille-zone" role="region" aria-label="Écart à la médiane par poste et par exercice" tabindex="0">
      <table class="grille">
        <thead><tr><th scope="col">Écart à la médiane<span class="en-pourcent">, en&nbsp;%</span></th>${points.map((p) => `<th scope="col">${p.exercice}</th>`).join('')}</tr></thead>
        <tbody>${lignes}</tbody>
      </table>
    </div>
    <ul class="legende legende-formes" aria-hidden="true">${FORMES.map((statut) => `<li>${formeHtml(statut)}${STATUTS[statut]}</li>`).join('')}</ul>`;
}

function afficherEvolution() {
  if (!lastHistory) return;
  const zone = document.getElementById('evolution-chart');
  zone.innerHTML = renderEvolutionChart(lastHistory.years, Math.max(300, Math.round(zone.clientWidth)));
}

// La courbe est dessinée à la largeur réelle : ses textes gardent leur taille sur téléphone.
let redimension = null;
window.addEventListener('resize', () => {
  clearTimeout(redimension);
  redimension = setTimeout(afficherEvolution, 150);
});

document.getElementById('btn-evolution').addEventListener('click', async () => {
  if (!lastReport) return;
  const years = document.getElementById('select-years').value;
  const btn = document.getElementById('btn-evolution');
  const loadingEl = document.getElementById('evolution-loading');
  const errorEl = document.getElementById('evolution-error');
  errorEl.classList.add('hidden');
  loadingEl.classList.remove('hidden');
  btn.disabled = true;
  try {
    const commune = lastReport.commune;
    const cp = commune.codes_postaux[0] || '';
    const res = await fetch(`/api/audit/history?commune=${encodeURIComponent(commune.nom)}&code_postal=${encodeURIComponent(cp)}&years=${encodeURIComponent(years)}`);
    const data = await lireJson(res);
    if (!res.ok) throw new Error(data.error || `Erreur ${res.status}`);
    if (!data.years.length) throw new Error("Aucun exercice exploitable trouvé sur la période.");
    lastHistory = data;
    afficherEvolution();
    document.getElementById('evolution-table-wrap').innerHTML = renderEvolutionTable(data.years);
  } catch (err) {
    errorEl.textContent = `Échec du chargement de l’évolution : ${typo(err.message)}`;
    errorEl.classList.remove('hidden');
  } finally {
    loadingEl.classList.add('hidden');
    btn.disabled = false;
  }
});

// ---- Export XLSX ----

document.getElementById('btn-export').addEventListener('click', async () => {
  if (!lastReport) return;
  const ExcelJS = window.ExcelJS;
  if (!ExcelJS) {
    alert('Export indisponible : bibliothèque Excel non chargée.');
    return;
  }
  const data = lastReport;
  const EUR = '#,##0" €"';
  const PCT = '+0%;-0%';
  // Mêmes couleurs que styles.css (bleu nuit, gris bleu, bleu très pâle), au format ARGB d'Excel.
  const INK = 'FF10284A';
  const GRIS = 'FF56677F';
  const PALE = 'FFEEF2F7';

  const styleHeader = (ws, cells) => cells.forEach((a) => {
    const c = ws.getCell(a);
    c.font = { bold: true, color: { argb: 'FFFFFFFF' }, size: 11 };
    c.fill = { type: 'pattern', pattern: 'solid', fgColor: { argb: INK } };
  });
  const lignesAlternees = (ws) => ws.eachRow((row, n) => {
    if (n < 3 || n % 2 === 0) return;
    for (let i = 1; i <= ws.columnCount; i++) {
      row.getCell(i).fill = { type: 'pattern', pattern: 'solid', fgColor: { argb: PALE } };
    }
  });

  const wb = new ExcelJS.Workbook();
  wb.creator = 'Balise IA';
  wb.created = new Date();

  const s1 = wb.addWorksheet('Synthèse', { views: [{ showGridLines: false }] });
  s1.columns = [{ width: 34 }, { width: 55 }];
  s1.mergeCells('A1:B1');
  const t = s1.getCell('A1');
  t.value = "Balise IA — Rapport d'analyse budgétaire";
  t.font = { bold: true, size: 15, color: { argb: INK } };
  s1.getRow(1).height = 24;
  [
    ['Commune', data.commune.nom],
    ['Code INSEE', data.commune.code_insee],
    ['Code postal', data.commune.codes_postaux[0] || ''],
    ['Exercice', data.exercice],
    ['Strate de comparaison', `${nombre(data.peer_group_size)} communes — ${data.strate_label}`],
    ["Date d'analyse", fmtDate(data.generated_at)],
    [],
    ["Indice d'efficacité (/100)", data.score.global],
    ['Verdict', data.score.verdict],
    ['Sous-score niveau de dépense (/100)', data.score.depenses ?? ''],
    ['Sous-score santé financière (/100)', data.score.sante_financiere ?? 'n/d'],
  ].forEach((r) => {
    const row = s1.addRow(r);
    row.getCell(1).font = { bold: true, color: { argb: GRIS } };
  });
  s1.getCell('B9').font = { bold: true, size: 13, color: { argb: INK } };
  if (data.peer_group_note) {
    s1.addRow([]);
    const noteRow = s1.addRow(['Remarque', data.peer_group_note]);
    noteRow.getCell(1).font = { bold: true, color: { argb: GRIS } };
    noteRow.getCell(2).alignment = { wrapText: true };
  }
  if (data.decp_coverage_note) {
    s1.addRow([]);
    const covRow = s1.addRow(['Couverture DECP', data.decp_coverage_note]);
    covRow.getCell(1).font = { bold: true, color: { argb: GRIS } };
    covRow.getCell(2).alignment = { wrapText: true };
  }
  const freshnessLine = buildFreshnessLine(data.data_freshness);
  if (freshnessLine) {
    s1.addRow([]);
    const freshRow = s1.addRow(['Fraîcheur des données', freshnessLine.replace('Fraîcheur des données : ', '')]);
    freshRow.getCell(1).font = { bold: true, color: { argb: GRIS } };
    freshRow.getCell(2).alignment = { wrapText: true };
  }

  const s2 = wb.addWorksheet('Catégories');
  s2.columns = [{ width: 34 }, { width: 18 }, { width: 18 }, { width: 16 }, { width: 16 }, { width: 14 }, { width: 14 }];
  s2.addRow(['Catégorie', 'Commune (€/hab)', 'Médiane strate (€/hab)', 'Écart', 'Statut', 'Communes comparées', 'Dans le score']);
  styleHeader(s2, ['A1', 'B1', 'C1', 'D1', 'E1', 'F1', 'G1']);
  data.categories.forEach((c) => {
    const row = s2.addRow([
      c.label,
      c.commune_par_habitant,
      c.peer_median_par_habitant,
      c.delta_pct,
      STATUTS[c.qualification] || c.qualification,
      c.peer_count,
      c.in_score === false ? 'Non (informatif)' : 'Oui',
    ]);
    row.getCell(2).numFmt = '#,##0.00" €"';
    row.getCell(3).numFmt = '#,##0.00" €"';
    row.getCell(4).numFmt = PCT;
  });
  lignesAlternees(s2);

  const h = data.sante_financiere;
  if (h) {
    const sh = wb.addWorksheet('Santé financière');
    sh.columns = [{ width: 44 }, { width: 20 }, { width: 22 }, { width: 16 }];
    sh.addRow(['Indicateur', 'Commune', 'Médiane du groupe', 'Note (/100)']);
    styleHeader(sh, ['A1', 'B1', 'C1', 'D1']);
    const r1 = sh.addRow(["Taux d'épargne brute", h.taux_epargne_brute, h.peer_taux_epargne_median, h.taux_epargne_note]);
    r1.getCell(2).numFmt = PCT;
    r1.getCell(3).numFmt = PCT;
    sh.addRow([
      'Capacité de désendettement (années)',
      h.epargne_brute_negative ? 'épargne brute ≤ 0' : h.capacite_desendettement_annees,
      h.peer_capacite_desendettement_median,
      h.desendettement_note,
    ]);
    [['Épargne brute (€/hab)', h.epargne_brute_par_habitant],
      ['Recettes de fonctionnement (€/hab)', h.recettes_fonctionnement_par_habitant],
      ['Encours de dette (€/hab)', h.encours_dette_par_habitant]].forEach(([label, v]) => {
      sh.addRow([label, v]).getCell(2).numFmt = '#,##0.00" €"';
    });
    sh.addRow([]);
    sh.addRow([`Plafond national de référence de la capacité de désendettement : ${h.plafond_desendettement_annees} ans.`]);
  }

  const s3 = wb.addWorksheet('Marchés notables');
  s3.columns = [{ width: 50 }, { width: 30 }, { width: 16 }, { width: 14 }, { width: 8 }];
  s3.addRow(['Objet', 'Titulaire(s)', 'Montant total (€)', 'Date', 'Lots']);
  styleHeader(s3, ['A1', 'B1', 'C1', 'D1', 'E1']);
  data.marches_notables.forEach((m) => {
    const row = s3.addRow([m.objet, (m.titulaires || []).join(', '), m.montant, m.date_notification, m.lot_count]);
    row.getCell(3).numFmt = EUR;
  });
  lignesAlternees(s3);

  const s4 = wb.addWorksheet('Communes comparées');
  s4.columns = [{ width: 34 }, { width: 16 }, { width: 14 }];
  s4.addRow(['Commune', 'Code INSEE', 'Population']);
  styleHeader(s4, ['A1', 'B1', 'C1']);
  (data.peer_communes || []).forEach((p) => {
    s4.addRow([p.nom, p.code_insee, p.population]);
  });
  lignesAlternees(s4);

  if (data.demographie && data.demographie.brackets && data.demographie.brackets.length) {
    const s6 = wb.addWorksheet('Démographie');
    s6.columns = [{ width: 20 }, { width: 14 }, { width: 10 }];
    s6.addRow([`Tranche d'âge (recensement ${data.demographie.millesime})`, 'Population', '% du total']);
    styleHeader(s6, ['A1', 'B1', 'C1']);
    data.demographie.brackets.forEach((b) => {
      const row = s6.addRow([b.label, b.population, b.population / data.demographie.population_totale]);
      row.getCell(3).numFmt = '0%';
    });
  }

  if (lastHistory && lastHistory.years.length) {
    const s5 = wb.addWorksheet('Évolution');
    const cats = lastHistory.years[lastHistory.years.length - 1].categories;
    s5.columns = [{ width: 34 }, ...lastHistory.years.map(() => ({ width: 12 }))];
    s5.addRow(['Poste (écart vs médiane)', ...lastHistory.years.map((y) => y.exercice)]);
    styleHeader(s5, lastHistory.years.map((_, i) => String.fromCharCode(66 + i) + '1').concat(['A1']));
    s5.addRow(['Score global (/100)', ...lastHistory.years.map((y) => y.global_score)]);
    cats.forEach(({ key, label }) => {
      const row = s5.addRow([label, ...lastHistory.years.map((y) => {
        const c = y.categories.find((cat) => cat.key === key);
        return c ? c.delta_pct : null;
      })]);
      for (let i = 2; i <= lastHistory.years.length + 1; i++) {
        row.getCell(i).numFmt = PCT;
      }
    });
  }

  const buf = await wb.xlsx.writeBuffer();
  const blob = new Blob([buf], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
  const safe = `${data.commune.nom} ${data.commune.codes_postaux[0] || ''}`.replace(/[\\/:*?"<>|]/g, '');
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `Balise IA - ${safe}.xlsx`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
});

// ---- Export PDF ----

document.getElementById('btn-export-pdf').addEventListener('click', async () => {
  if (!lastReport) return;
  const btn = document.getElementById('btn-export-pdf');
  const label = btn.querySelector('span');
  const originalLabel = label.textContent;
  btn.disabled = true;
  label.textContent = 'Préparation…';
  try {
    const data = lastReport;
    const cp = data.commune.codes_postaux[0] || '';
    const url = buildAuditUrl('/api/audit/pdf', data.commune.nom, cp, data.exercice, lastCompareTo);
    const res = await fetch(url);
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.error || `Erreur ${res.status}`);
    }
    const blob = await res.blob();
    const safe = `${data.commune.nom} ${cp}`.replace(/[\\/:*?"<>|]/g, '');
    const objectUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = objectUrl;
    a.download = `Balise IA - ${safe}.pdf`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 2000);
  } catch (err) {
    alert(`Export PDF impossible : ${err.message}`);
  } finally {
    btn.disabled = false;
    label.textContent = originalLabel;
  }
});

// ---- Classement national (calcul en masse) ----

let classementTri = 'asc';
let classementBreadcrumbStack = [{ label: 'France', render: () => loadClassementRegions() }];

function rangHtml(c, rang, lieu) {
  const sous = (v) => (absent(v) ? 'n/d' : v);
  return `<li><button type="button" class="classement-row" data-code="${escapeHtml(c.code_insee)}">
      ${rang ? `<span class="rang chiffres">${rang}</span>` : ''}
      <span class="rang-nom">${texte(c.nom)}</span>
      <span class="rang-lieu">${lieu}</span>
      <span class="rang-sous chiffres"><span class="sr">Niveau de dépense </span>${sous(c.depenses_score)}</span>
      <span class="rang-sous chiffres"><span class="sr">Santé financière </span>${sous(c.sante_score)}</span>
      <span class="rang-score chiffres"><span class="sr">Score </span>${c.global_score}<small>/100</small></span>
      <span class="rang-verdict">${escapeHtml(c.verdict)}</span>
    </button></li>`;
}

function rangTeteHtml(avecRang, lieu) {
  return `<div class="rang-tete" aria-hidden="true">${avecRang ? '<span>Rang</span>' : ''}<span>Commune</span><span>${lieu}</span><span class="droite sous">Niveau de dépense</span><span class="droite sous">Santé financière</span><span class="droite">Score</span><span>Verdict</span></div>`;
}

function ouvrirAuClic(conteneur) {
  conteneur.querySelectorAll('.classement-row').forEach((row) => {
    row.addEventListener('click', () => openClassementCommune(row.dataset.code));
  });
}

function etatHtml(message) {
  return `<p class="vide">${texte(message)}</p>`;
}

function erreurHtml(message) {
  return `<p class="message" role="alert">${texte(message)}</p>`;
}

document.getElementById('btn-show-classement').addEventListener('click', () => {
  showScreen('classement');
  loadClassementCoverage();
  loadClassementNational();
  loadClassementRegions();
});

document.getElementById('btn-classement-back').addEventListener('click', () => {
  showScreen('input');
});

function setActiveTriButton() {
  document.querySelectorAll('.classement-tri-btn').forEach((b) => {
    b.setAttribute('aria-pressed', String(b.dataset.tri === classementTri));
  });
}

document.querySelectorAll('.classement-tri-btn').forEach((btn) => {
  btn.addEventListener('click', () => {
    classementTri = btn.dataset.tri;
    setActiveTriButton();
    loadClassementNational();
  });
});
setActiveTriButton();

async function loadClassementCoverage() {
  const el = document.getElementById('classement-coverage');
  try {
    const res = await fetch('/api/classement/coverage');
    const data = await lireJson(res);
    if (!res.ok) throw new Error(data.error || `Erreur ${res.status}`);
    const date = data.plus_ancien_calcul ? fmtDate(data.plus_ancien_calcul) : null;
    const exclues = data.communes_exclues || [];
    const s = (n) => (n > 1 ? 's' : '');
    el.innerHTML = escapeHtml(`${nombre(data.communes_calculees)} commune${s(data.communes_calculees)} calculée${s(data.communes_calculees)}` +
      (data.communes_en_echec ? `, ${data.communes_en_echec} en échec` : '') +
      (data.communes_ancienne_methode ? `, ${data.communes_ancienne_methode} en cours de recalcul (nouvelle méthode)` : '') +
      (date ? `, plus ancien calcul le ${date}` : '') + '.') +
      (exclues.length
        ? `<details class="repartition"><summary>${exclues.length} commune${s(exclues.length)} hors classement</summary>` +
          exclues.map((e) => `<p class="couverture-ligne"><strong>${texte(e.nom || e.code_insee)}</strong> : ${texte(e.raison)}</p>`).join('') +
          '</details>'
        : '');
  } catch (err) {
    el.textContent = `Couverture indisponible : ${err.message}`;
  }
}

async function loadClassementNational() {
  const listEl = document.getElementById('classement-national-list');
  listEl.innerHTML = etatHtml('Chargement…');
  try {
    const res = await fetch(`/api/classement/national?tri=${classementTri}&limit=20`);
    const rows = await lireJson(res);
    if (!res.ok) throw new Error(rows.error || `Erreur ${res.status}`);
    if (!rows.length) {
      listEl.innerHTML = etatHtml("Aucune commune calculée pour l'instant : lancez scripts/compute_rankings.py.");
      return;
    }
    listEl.innerHTML = `${rangTeteHtml(true, 'Département')}<ol class="rangs">${rows.map((c, i) => rangHtml(c, i + 1, texte(c.departement || ''))).join('')}</ol>`;
    ouvrirAuClic(listEl);
  } catch (err) {
    listEl.innerHTML = erreurHtml(err.message);
  }
}

function renderBreadcrumb() {
  document.getElementById('classement-breadcrumb').innerHTML = classementBreadcrumbStack.map((crumb, i) => {
    const isLast = i === classementBreadcrumbStack.length - 1;
    return isLast
      ? `<span aria-current="page">${texte(crumb.label)}</span>`
      : `<button type="button" class="classement-crumb lien" data-idx="${i}">${texte(crumb.label)}</button>`;
  }).join('<span class="fil-separateur" aria-hidden="true">/</span>');
  document.querySelectorAll('.classement-crumb').forEach((btn) => {
    btn.addEventListener('click', () => {
      const idx = Number(btn.dataset.idx);
      classementBreadcrumbStack = classementBreadcrumbStack.slice(0, idx + 1);
      classementBreadcrumbStack[idx].render();
    });
  });
}

function summaryCardsHtml(rows, { nameKey, onClickAttr }) {
  if (!rows.length) return etatHtml("Aucune donnée calculée pour l'instant à ce niveau.");
  return `<div class="regions">${rows.map((r) => `
    <button type="button" class="classement-card" ${onClickAttr(r)}>
      <span class="region-nom">${texte(r[nameKey])}</span>
      <span class="region-ligne">
        <span class="region-score chiffres">${nombre(r.score_moyen)}<small>/100</small></span>
        <span>${r.nb_communes} commune${r.nb_communes > 1 ? 's' : ''}</span>
      </span>
    </button>
  `).join('')}</div>`;
}

async function loadClassementRegions() {
  classementBreadcrumbStack = [{ label: 'France', render: () => loadClassementRegions() }];
  renderBreadcrumb();
  const el = document.getElementById('classement-drilldown');
  el.innerHTML = etatHtml('Chargement…');
  try {
    const res = await fetch('/api/classement/regions');
    const rows = await lireJson(res);
    if (!res.ok) throw new Error(rows.error || `Erreur ${res.status}`);
    el.innerHTML = summaryCardsHtml(rows, {
      nameKey: 'region',
      onClickAttr: (r) => `data-code="${r.code_region}" data-nom="${escapeHtml(r.region)}"`,
    });
    el.querySelectorAll('.classement-card').forEach((card) => {
      card.addEventListener('click', () => loadClassementDepartements(card.dataset.code, card.dataset.nom));
    });
  } catch (err) {
    el.innerHTML = erreurHtml(err.message);
  }
}

async function loadClassementDepartements(codeRegion, regionNom) {
  classementBreadcrumbStack = [
    { label: 'France', render: () => loadClassementRegions() },
    { label: regionNom, render: () => loadClassementDepartements(codeRegion, regionNom) },
  ];
  renderBreadcrumb();
  const el = document.getElementById('classement-drilldown');
  el.innerHTML = etatHtml('Chargement…');
  try {
    const res = await fetch(`/api/classement/departements?code_region=${encodeURIComponent(codeRegion)}`);
    const rows = await lireJson(res);
    if (!res.ok) throw new Error(rows.error || `Erreur ${res.status}`);
    el.innerHTML = summaryCardsHtml(rows, {
      nameKey: 'departement',
      onClickAttr: (r) => `data-code="${r.code_departement}" data-nom="${escapeHtml(r.departement)}"`,
    });
    el.querySelectorAll('.classement-card').forEach((card) => {
      card.addEventListener('click', () => loadClassementCommunes(card.dataset.code, card.dataset.nom, regionNom, codeRegion));
    });
  } catch (err) {
    el.innerHTML = erreurHtml(err.message);
  }
}

async function loadClassementCommunes(codeDepartement, departementNom, regionNom, codeRegion) {
  classementBreadcrumbStack = [
    { label: 'France', render: () => loadClassementRegions() },
    { label: regionNom, render: () => loadClassementDepartements(codeRegion, regionNom) },
    { label: departementNom, render: () => loadClassementCommunes(codeDepartement, departementNom, regionNom, codeRegion) },
  ];
  renderBreadcrumb();
  const el = document.getElementById('classement-drilldown');
  el.innerHTML = etatHtml('Chargement…');
  try {
    const res = await fetch(`/api/classement/communes?code_departement=${encodeURIComponent(codeDepartement)}&tri=${classementTri}`);
    const rows = await lireJson(res);
    if (!res.ok) throw new Error(rows.error || `Erreur ${res.status}`);
    if (!rows.length) {
      el.innerHTML = etatHtml('Aucune commune calculée dans ce département.');
      return;
    }
    el.innerHTML = `<div class="sans-rang">${rangTeteHtml(false, 'Population')}<ol class="rangs">${rows.map((c) => rangHtml(c, null, fmtPop(c.population))).join('')}</ol></div>`;
    ouvrirAuClic(el);
  } catch (err) {
    el.innerHTML = erreurHtml(err.message);
  }
}

async function openClassementCommune(codeInsee) {
  try {
    const res = await fetch(`/api/classement/commune/${encodeURIComponent(codeInsee)}`);
    const data = await lireJson(res);
    if (!res.ok) throw new Error(data.error || `Erreur ${res.status}`);
    lastReport = data;
    lastHistory = null;
    lastCompareTo = [];
    resetEvolutionSection();
    renderReport(data);
    showScreen('report');
  } catch (err) {
    alert(`Impossible d'ouvrir ce rapport : ${err.message}`);
  }
}
