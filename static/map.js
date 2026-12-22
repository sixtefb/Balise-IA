'use strict';

// Carte de France cliquable par région (écran de saisie) : sélectionner une
// région affiche ses communes de plus de 10 000 habitants, cliquer une
// commune remplit le formulaire de recherche existant. La barre de
// recherche reste l'entrée principale — cette carte est une seconde façon
// d'arriver au même résultat, pas un remplacement.

function _eachCoord(coords, cb) {
  if (typeof coords[0] === 'number') {
    cb(coords);
    return;
  }
  coords.forEach((c) => _eachCoord(c, cb));
}

function _computeBounds(features) {
  let minLon = Infinity;
  let maxLon = -Infinity;
  let minLat = Infinity;
  let maxLat = -Infinity;
  features.forEach((f) => {
    _eachCoord(f.geometry.coordinates, ([lon, lat]) => {
      if (lon < minLon) minLon = lon;
      if (lon > maxLon) maxLon = lon;
      if (lat < minLat) minLat = lat;
      if (lat > maxLat) maxLat = lat;
    });
  });
  return { minLon, maxLon, minLat, maxLat };
}

async function _fetchJson(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`Erreur ${res.status}`);
  return res.json();
}

async function initFranceMap({ svgEl, hintEl, panelEl, panelHeadEl, panelListEl, onSelectCommune }) {
  let geojson;
  let communes;
  try {
    [geojson, communes] = await Promise.all([
      _fetchJson('/data/regions.geojson'),
      _fetchJson('/api/communes'),
    ]);
  } catch (err) {
    hintEl.textContent = 'Carte indisponible pour l’instant. Utilisez la recherche ci-dessus.';
    return;
  }

  const bounds = _computeBounds(geojson.features);
  const midLatRad = ((bounds.minLat + bounds.maxLat) / 2) * (Math.PI / 180);
  const cosLat = Math.cos(midLatRad);
  const spanX = (bounds.maxLon - bounds.minLon) * cosLat;
  const spanY = bounds.maxLat - bounds.minLat;
  const viewW = 600;
  const pad = 12;
  const viewH = Math.round((viewW * spanY) / spanX);
  const scale = Math.min((viewW - 2 * pad) / spanX, (viewH - 2 * pad) / spanY);

  const project = ([lon, lat]) => {
    const x = pad + (lon - bounds.minLon) * cosLat * scale;
    const y = pad + (bounds.maxLat - lat) * scale;
    return [x, y];
  };

  const ringPath = (ring) =>
    ring
      .map((pt, i) => {
        const [x, y] = project(pt);
        return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(' ') + 'Z';

  const geometryPath = (geometry) => {
    if (geometry.type === 'Polygon') {
      return geometry.coordinates.map(ringPath).join(' ');
    }
    if (geometry.type === 'MultiPolygon') {
      return geometry.coordinates.map((poly) => poly.map(ringPath).join(' ')).join(' ');
    }
    return '';
  };

  const communesByRegion = {};
  communes.forEach((c) => {
    if (!communesByRegion[c.code_region]) communesByRegion[c.code_region] = [];
    communesByRegion[c.code_region].push(c);
  });
  Object.values(communesByRegion).forEach((list) => list.sort((a, b) => b.population - a.population));

  svgEl.setAttribute('viewBox', `0 0 ${viewW} ${viewH}`);
  const svgNS = 'http://www.w3.org/2000/svg';

  // Contour de la région atteinte au clavier, dessiné par-dessus ses voisines
  // (un contour sur la région elle-même serait en partie recouvert).
  const focusEl = document.createElementNS(svgNS, 'path');
  focusEl.setAttribute('class', 'region-focus');

  geojson.features.forEach((feature) => {
    const { code, nom } = feature.properties;
    const nb = (communesByRegion[code] || []).length;
    const path = document.createElementNS(svgNS, 'path');
    path.setAttribute('d', geometryPath(feature.geometry));
    path.setAttribute('class', 'region-path');
    path.setAttribute('role', 'button');
    path.setAttribute('tabindex', '0');
    path.setAttribute('aria-pressed', 'false');
    path.setAttribute('aria-label', `${nom}, ${nb} commune${nb > 1 ? 's' : ''} de plus de 10 000 habitants`);
    path.dataset.code = code;
    path.dataset.nom = nom;
    path.addEventListener('click', () => selectRegion(code, nom));
    path.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      e.preventDefault();
      selectRegion(code, nom);
      panelHeadEl.focus();
    });
    path.addEventListener('focus', () => {
      if (!path.matches(':focus-visible')) return;
      focusEl.setAttribute('d', path.getAttribute('d'));
      focusEl.classList.toggle('sur-active', path.classList.contains('active'));
    });
    path.addEventListener('blur', () => focusEl.removeAttribute('d'));
    svgEl.appendChild(path);
  });
  svgEl.appendChild(focusEl);

  function selectRegion(code, nom) {
    svgEl.querySelectorAll('.region-path').forEach((p) => {
      p.classList.toggle('active', p.dataset.code === code);
      p.setAttribute('aria-pressed', String(p.dataset.code === code));
    });
    const list = communesByRegion[code] || [];
    renderPanel(nom, list);
  }

  function renderPanel(nom, list) {
    panelHeadEl.textContent = `${nom.replace(/'/g, '’')} : ${list.length} commune${list.length > 1 ? 's' : ''} de plus de 10\u00a0000\u00a0habitants`;
    panelListEl.innerHTML = list
      .map(
        (c) => `
        <button type="button" class="commune-item" data-nom="${_escapeAttr(c.nom)}" data-cp="${_escapeAttr(c.code_postal || '')}">
          <span>${_escapeHtml(c.nom.replace(/'/g, '’'))}</span>
          <span class="pop">${(c.population || 0).toLocaleString('fr-FR').replace(/\u202f/g, '\u00a0')}\u00a0hab.</span>
        </button>`
      )
      .join('');
    panelListEl.querySelectorAll('.commune-item').forEach((btn) => {
      btn.addEventListener('click', () => onSelectCommune(btn.dataset.nom, btn.dataset.cp));
    });
    panelListEl.scrollTop = 0;
    panelEl.classList.remove('hidden');
    hintEl.classList.add('hidden');
  }
}

function _escapeHtml(str) {
  const div = document.createElement('div');
  div.textContent = str == null ? '' : String(str);
  return div.innerHTML;
}

function _escapeAttr(str) {
  return _escapeHtml(str).replace(/"/g, '&quot;');
}

document.addEventListener('DOMContentLoaded', () => {
  const svgEl = document.getElementById('france-map');
  if (!svgEl) return;
  initFranceMap({
    svgEl,
    hintEl: document.getElementById('map-hint'),
    panelEl: document.getElementById('commune-panel'),
    panelHeadEl: document.getElementById('commune-panel-head'),
    panelListEl: document.getElementById('commune-panel-list'),
    onSelectCommune: (nom, codePostal) => {
      const villeEl = document.getElementById('input-ville');
      const cpEl = document.getElementById('input-cp');
      if (villeEl) villeEl.value = nom;
      if (cpEl) cpEl.value = codePostal;
      // Le bouton reçoit le focus : la commune est remplie, il ne reste qu'à lancer.
      villeEl?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      document.querySelector('#form-analyse button[type="submit"]')?.focus({ preventScroll: true });
    },
  });
});
