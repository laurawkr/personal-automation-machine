const $ = selector => document.querySelector(selector);
const entries = Object.entries;
const dialog = $('dialog');
const picked = {};
let page = 'agents';
let token, original, config, revision, status;
let conflicted = false;

function el(tag, className = '', ...children) {
  const node = document.createElement(tag);
  node.className = className;
  node.append(...children);
  return node;
}

const row = (...nodes) => el('div', 'bar', ...nodes);
const text = value => el('p', '', value);
const section = (title, ...children) => el('section', 'card', el('h2', '', title), ...children);
const title = id => id.replace(/[-_]/g, ' ').replace(/^./, c => c.toUpperCase());

function facts(values) {
  const dl = el('dl');
  for (const [key, value] of entries(values)) {
    if (value != null) dl.append(el('dt', '', key), el('dd', '', value));
  }
  return dl;
}

async function api(path, body) {
  const headers = { Authorization: 'Bearer ' + token };
  if (body) headers['Content-Type'] = 'application/json';
  const response = await fetch('/api/' + path, {
    headers, method: body ? 'POST' : 'GET', body: JSON.stringify(body),
    cache: 'no-store', credentials: 'omit', redirect: 'error',
  }).catch(() => null);
  if (!response) throw Error('Cannot reach PAM. Check connectivity and try again.');
  const data = await response.json().catch(() => null);
  if (response.status === 409) {
    conflicted = true;
    updateActions();
    throw Error('The file changed elsewhere. Your edits are still here. Reload before editing again.');
  }
  if (response.status === 401 || response.status === 403) {
    throw Error('Access denied. Check your admin token.');
  }
  if (!response.ok || !data) {
    throw Error(typeof data?.detail === 'string' ? data.detail : 'PAM could not complete the request.');
  }
  return data;
}

function differences(before = original, after = config, path = []) {
  if (before === after) return [];
  if (before && typeof before === 'object' && !Array.isArray(before)) {
    return entries(before).flatMap(([key, value]) => differences(value, after[key], [...path, key]));
  }
  if (Array.isArray(before)) return [];
  return [{ path: path.join(' / '), before, after }];
}

function updateActions(message, error = false) {
  const n = differences().length;
  $('#discard').disabled = !n && !conflicted;
  $('#discard').textContent = conflicted ? 'Reload latest' : 'Discard';
  $('#review').disabled = !n || conflicted;
  $('#validate').disabled = conflicted;
  $('#notice').className = error ? 'error' : '';
  $('#notice').textContent = message || (n ? n + ' unsaved ' + (n === 1 ? 'change' : 'changes') : 'No unsaved changes');
}

function field(label, object, key, { choices, multiline, changed, numeric } = {}) {
  const input = el(choices ? 'select' : multiline ? 'textarea' : 'input');
  if (choices) {
    for (const [value, caption] of choices) input.add(new Option(caption, value));
  }
  if (numeric) {
    input.type = 'number';
    input.step = '1';
    [input.min, input.max] = numeric;
  } else if (!choices) {
    input.maxLength = multiline ? 6000 : key === 'name' ? 100 : 120;
    input.spellcheck = false;
  }
  input.value = object[key] ?? '';
  input.addEventListener('input', () => {
    object[key] = numeric ? (input.value === '' ? null : Number(input.value)) :
      choices ? input.value || null : input.value;
    changed?.();
    updateActions();
  });
  return el('label', '', label, input);
}

function toggle(label, object, changed) {
  const input = el('input');
  input.type = 'checkbox';
  input.checked = object.enabled;
  input.setAttribute('aria-label', 'Enable ' + label);
  const caption = el('span');
  const refresh = () => { caption.textContent = input.checked ? 'Enabled' : 'Disabled'; };
  refresh();
  input.onchange = () => {
    object.enabled = input.checked;
    refresh();
    changed?.();
    updateActions();
  };
  return el('label', 'switch', input, caption);
}

function modelName(alias) {
  const binding = config.models[alias];
  return binding ? binding.provider + ' / ' + binding.model : 'Unconfigured';
}

function agentView(id, agent) {
  const options = Object.keys(config.models).map(alias => [alias, alias]);
  const routes = el('div', 'routes');
  const effective = el('small');
  const defaultAlias = () => agent.model || config.default_model;

  function renderJobs() {
    effective.textContent = modelName(defaultAlias());
    const open = [...routes.querySelectorAll('details')].map(item => item.open);
    routes.replaceChildren();
    for (const [key, job] of entries(agent.jobs)) {
      const resolved = el('small');
      const refresh = () => {
        resolved.textContent = modelName(job.model || defaultAlias());
      };
      refresh();
      const control = field('Model', job, 'model', {
        choices: [['', 'Inherit · ' + defaultAlias()], ...options], changed: refresh,
      });
      control.append(resolved);
      control.querySelector('select').setAttribute('aria-label', title(key) + ' model');
      const more = el('details', '', el('summary', '', 'Job instructions'),
        text('Capability · ' + job.kind),
        field('Additional instructions', job, 'instructions', { multiline: true }));
      more.open = open[routes.childElementCount] || false;
      const group = el('div', 'job',
        el('div', '', el('h3', '', title(key)), el('code', '', 'pam-job-' + key)),
        control, toggle(title(key), job), more);
      routes.append(group);
    }
  }

  const profileModel = field('Default model', agent, 'model', {
    choices: [['', 'System · ' + config.default_model], ...options], changed: renderJobs,
  });
  profileModel.append(effective);
  renderJobs();
  const sidebarItem = () => $('aside [aria-current="true"]');
  return el('div', 'stack',
    el('section', 'card',
      row(el('h2', '', 'Agent profile'), toggle(id, agent, () => {
        sidebarItem().classList.toggle('off', !agent.enabled);
      })),
      el('div', 'grid',
        field('Display name', agent, 'name', {
          changed: () => {
            sidebarItem().querySelector('strong').textContent = agent.name || id;
            $('aside select').selectedOptions[0].text = agent.name ? agent.name + ' (' + id + ')' : id;
          },
        }), profileModel),
      field('Role instructions', agent, 'instructions', { multiline: true })),
    section('Job routing', text('Use the label under each job name to route a Jira ticket.'), routes),
    section('Jira identity', facts({
      'Account ID': agent.account_id, 'Token variable': agent.token_env, 'Daily run limit': agent.daily_limit,
    })));
}

function modelView(alias, binding) {
  const profiles = [];
  for (const [key, agent] of entries(config.agents)) {
    for (const [job, data] of entries(agent.jobs)) {
      if ((data.model || agent.model || config.default_model) === alias) {
        profiles.push(el('li', '', (agent.name || key) + ' / ' + title(job)));
      }
    }
  }
  return el('div', 'stack',
    section(alias, text('Changing the model ID applies to all jobs using this alias.'),
      field('Provider model ID', binding, 'model', {
        choices: config.budget ? Object.keys(config.budget.rates).map(id => [id, id]) : undefined,
      }),
      facts({
        Provider: binding.provider, 'Token variable': binding.token_env,
        'Output token limit': binding.max_tokens, 'System default': alias === config.default_model ? 'Yes' : 'No',
      })),
    section('Assigned jobs', profiles.length ? el('ul', '', ...profiles) : text('No jobs use this alias.')));
}

function projectView(id, project) {
  const cards = entries(project.repositories).map(([key, repo]) =>
    section(title(key), facts({
      'Jira label': el('code', '', 'pam-repo-' + key),
      Repository: repo.slug, 'Base branch': repo.base, 'Allowed paths': repo.paths.join(', '),
      'Context files': repo.files?.join(', '), 'Read token variable': repo.token_env,
      'PR token variable': repo.publisher_env,
    })));
  return el('div', 'stack',
    section(project.name || id, text('Edit routing and permissions in the private configuration file.'),
      facts({
        'Jira space': project.space, 'Cloud ID': project.cloud_id, 'Reviewer ID': project.reviewer_id,
        'Intake status': project.status, 'Task type ID': project.task_type_id,
        Agents: project.agents.map(key => config.agents[key].name || key).join(', '),
      })), ...cards);
}

function budgetView(budget) {
  const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format;
  const estimate = micros => micros > 0 && micros < 10000 ? '<$0.01' : usd(micros / 1e6);
  // Round down so a partial cent cannot appear as spendable credit.
  const available = Math.floor(budget.available_microusd / 10000) / 100;
  return section('Monthly budget · ' + budget.month + ' UTC',
    text('PAM estimates its own usage locally. Other spending is a planned allocation.'),
    el('div', 'grid',
      facts({
        'PAM limit': usd(budget.pipeline_usd),
        'Estimated spend': estimate(budget.spent_microusd),
        'Pending holds': estimate(budget.reserved_microusd),
        'Charges above estimate': budget.overruns,
        'Available to PAM': el('strong', '', usd(available)),
      }),
      facts({
        'Total budget': usd(budget.monthly_usd),
        'Other spending': usd(budget.other_usd),
        'Unallocated': usd(budget.buffer_usd),
      })));
}

function systemView() {
  const health = status?.health;
  const activity = (status?.recent || []).map(run => {
    const when = new Date(run.started * 1000).toLocaleString();
    const item = el('li', 'event', row(
      el('strong', '', [run.project, run.agent, run.job].join(' / ')), el('span', 'badge', run.status)),
      el('small', '', when + ' · ' + run.model));
    if (run.detail) item.append(text(run.detail));
    return item;
  });
  return el('div', 'stack',
    section('System health', health ? facts({
      Status: health.ok ? 'Healthy' : 'Check system', 'Disk free': health.free_mb + ' MB',
      Running: health.running, 'Stale runs': health.stale, 'Uncertain runs': health.uncertain,
      Database: health.sqlite_ok ? 'Healthy' : 'Check database',
      Claims: health.claims + ' / ' + health.claim_capacity,
      'Proposal storage': health.proposal_bytes + ' / ' + health.proposal_capacity + ' bytes',
    }) : text('Status unavailable. Try refreshing.')),
    ...(health?.budget ? [budgetView(health.budget)] : []),
    section('Runtime limits', facts({
      Dispatch: config.runtime.dispatch ? 'Enabled' : 'Disabled', 'State directory': config.runtime.state_dir,
      'Items per poll': config.runtime.max_items,
    }), el('div', 'grid limits',
      field('Retention (days)', config.runtime, 'retention_days', { numeric: [1, 90] }),
      field('Minimum free disk (MB)', config.runtime, 'min_free_mb', { numeric: [128, 10000000] }),
      field('Concurrent runs', config.runtime, 'max_concurrent', { numeric: [1, 8] }))),
    section('Recent runs', activity.length ? el('ol', '', ...activity) : text('No recent runs to display.')));
}

function render() {
  $('#title').textContent = title(page);
  $('#refresh').hidden = page !== 'system';
  for (const button of document.querySelectorAll('nav button')) {
    button.setAttribute('aria-current', button.dataset.page === page ? 'page' : 'false');
  }
  const panel = $('#panel');
  if (page === 'system') {
    panel.replaceChildren(systemView());
    return;
  }
  const items = config[page];
  const view = { agents: agentView, models: modelView, projects: projectView }[page];
  const id = Object.hasOwn(items, picked[page]) ? picked[page] : Object.keys(items)[0];
  if (!id) {
    panel.replaceChildren(text('No ' + page + ' configured.'));
    return;
  }
  const list = el('aside', 'card ' + page);
  const picker = el('select');
  picker.setAttribute('aria-label', 'Choose from ' + page);
  picker.onchange = () => {
    picked[page] = picker.value;
    render();
    $('aside select').focus();
  };
  list.append(picker);
  for (const [key, item] of entries(items)) {
    const name = item.name ? item.name + ' (' + key + ')' : key;
    picker.add(new Option(name, key, false, key === id));
    const button = el('button', item.enabled === false ? 'off' : '',
      el('strong', '', item.name || key), el('small', '', item.space || item.provider || key));
    button.setAttribute('aria-current', String(key === id));
    button.onclick = () => {
      picked[page] = key;
      render();
      $('aside [aria-current="true"]').focus();
    };
    list.append(button);
  }
  panel.replaceChildren(el('div', 'layout', list, view(id, items[id])));
}

function load(data) {
  original = data.config;
  config = structuredClone(original);
  revision = data.revision;
  conflicted = false;
  render();
  updateActions();
}

async function refreshStatus() {
  $('#refresh').disabled = true;
  status = await api('status').catch(() => null);
  const health = status?.health;
  $('#summary').className = health?.ok ? 'ok' : '';
  $('#summary').textContent = !health ? 'Status unavailable' : health.ok ? 'Healthy' : 'Check system';
  if (config && page === 'system') render();
  $('#refresh').disabled = false;
}

$('#login').onsubmit = async event => {
  event.preventDefault();
  $('#auth-error').textContent = '';
  const button = $('#login button');
  button.disabled = true;
  token = $('#token').value.trim();
  $('#token').value = '';
  try {
    load(await api('config'));
    $('#login').hidden = true;
    for (const element of document.querySelectorAll('#session, nav, footer, #settings')) element.hidden = false;
    await refreshStatus();
  } catch (error) {
    token = '';
    $('#auth-error').textContent = error.message;
  } finally {
    button.disabled = false;
  }
};

for (const button of document.querySelectorAll('nav button')) {
  button.onclick = () => { page = button.dataset.page; render(); };
}

$('#refresh').onclick = refreshStatus;
$('#lock').onclick = () => {
  if (!differences().length || confirm('Discard your changes and lock settings?')) {
    token = '';
    config = original = null;
    location.reload();
  }
};

$('#discard').onclick = async () => {
  if (!confirm('Discard all pending changes and load the saved settings?')) return;
  try {
    load(await api('config'));
  } catch (error) {
    updateActions(error.message, true);
  }
};

$('#validate').onclick = async () => {
  const draft = config;
  const body = JSON.stringify(draft);
  $('#validate').disabled = true;
  try {
    await api('validate', { config, revision });
    if (draft === config && JSON.stringify(config) === body) updateActions('Configuration is valid.');
  } catch (error) {
    updateActions(error.message, true);
  } finally {
    $('#validate').disabled = conflicted;
  }
};

const display = value => value === null ? 'Inherit' : value === '' ? '(empty)' : String(value);
$('#review').onclick = () => {
  $('#save-error').textContent = '';
  const changes = differences().map(({ path, before, after }) => el('div', 'change',
    el('strong', '', path), el('del', '', display(before)), el('ins', '', display(after))));
  $('#changes').replaceChildren(...changes);
  dialog.showModal();
};

$('#back').onclick = () => dialog.close();
dialog.oncancel = event => { if ($('#back').disabled) event.preventDefault(); };
$('#save').onclick = async () => {
  $('#back').disabled = $('#save').disabled = true;
  $('#save-error').textContent = '';
  try {
    const body = { config, revision };
    await api('validate', body);
    load(await api('config', body));
    dialog.close();
    updateActions('Settings saved.');
  } catch (error) {
    if (conflicted) {
      dialog.close();
      updateActions(error.message, true);
    } else {
      $('#save-error').textContent = error.message;
    }
  } finally {
    $('#back').disabled = $('#save').disabled = false;
  }
};

window.addEventListener('beforeunload', event => {
  if (config && differences().length) event.preventDefault();
});
