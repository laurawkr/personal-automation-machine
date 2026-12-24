const $ = selector => document.querySelector(selector);
const entries = Object.entries;
const dialog = $('dialog');
const picked = {};
let page = 'agents';
let token, original, config, revision, status;
let conflicted = false;
let editorError = false;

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
  if (JSON.stringify(before) === JSON.stringify(after)) return [];
  const objects = value => value && typeof value === 'object' && !Array.isArray(value);
  if (objects(before) && objects(after)) {
    return [...new Set([...Object.keys(before), ...Object.keys(after)])].flatMap(key =>
      differences(before[key], after[key], [...path, key]));
  }
  return [{ path: path.join(' / '), before, after }];
}

function button(caption, action) {
  const node = el('button', '', caption);
  node.type = 'button';
  node.onclick = action;
  return node;
}

function booleanField(label, object, key) {
  const input = el('input');
  input.type = 'checkbox';
  input.checked = object[key];
  input.onchange = () => { object[key] = input.checked; updateActions(); };
  return el('label', 'switch', input, label);
}

function jsonField(label, object, key, fallback) {
  const input = el('textarea');
  input.value = JSON.stringify(object[key] ?? fallback, null, 2);
  input.spellcheck = false;
  const feedback = el('small');
  input.oninput = () => {
    try {
      object[key] = JSON.parse(input.value);
      input.setCustomValidity('');
      feedback.textContent = '';
    } catch {
      input.setCustomValidity('Enter valid JSON');
      feedback.textContent = 'Enter valid JSON before saving.';
    }
    editorError = !!document.querySelector('#panel :invalid');
    updateActions();
  };
  return el('label', '', label, input, feedback);
}

function addAgent() {
  const id = prompt('Agent identifier, for example support');
  if (id === null) return;
  if (!/^[a-z][a-z0-9_-]{0,47}$/.test(id) || Object.hasOwn(config.agents, id)) {
    updateActions('Choose a unique lowercase identifier.', true); return;
  }
  config.agents[id] = {
    name: title(id), account_id: 'configure-' + id,
    token_env: 'PAM_JIRA_' + id.toUpperCase().replace(/-/g, '_'),
    instructions: 'Help with the assigned request using the supplied evidence.',
    enabled: false, model: null, daily_limit: 10, permissions: [], confluence_token_env: null,
    jobs: { research: { kind: 'research', instructions: 'Summarize findings and identify missing evidence.', enabled: true, model: null } },
  };
  picked.agents = id;
  render(); updateActions('Configure the Jira identity, then add this agent to a project.');
}

function addProject() {
  const id = prompt('Project identifier, for example support');
  if (id === null) return;
  if (!/^[a-z][a-z0-9_-]{0,47}$/.test(id) || Object.hasOwn(config.projects, id)) {
    updateActions('Choose a unique lowercase identifier.', true); return;
  }
  config.projects[id] = {
    name: title(id), cloud_id: '', space: '', reviewer_id: '', agents: [],
    status: 'To Do', done_status: 'Done', task_type_id: '', repositories: {},
    approval_mode: 'task', planner_agent: null, require_sprint: false, sprint_field: null,
    blocked_status: 'Blocked', escalation_hours: 24, opt_in_label: '', meeting: null,
  };
  picked.projects = id;
  render(); updateActions('Enter the Jira connection and select the agents for this project.');
}

function roster(project) {
  const list = el('div', 'stack');
  for (const [id, agent] of entries(config.agents)) {
    const input = el('input');
    input.type = 'checkbox';
    input.checked = project.agents.includes(id);
    input.onchange = () => {
      project.agents = input.checked ? [...project.agents, id] : project.agents.filter(key => key !== id);
      updateActions();
    };
    list.append(el('label', 'switch', input, agent.name + ' (' + id + ')'));
  }
  return list;
}

function removeAgent(id) {
  if (!confirm('Remove this agent from the configuration and all project rosters?')) return;
  delete config.agents[id];
  for (const project of Object.values(config.projects)) {
    project.agents = project.agents.filter(agent => agent !== id);
    if (project.planner_agent === id) project.planner_agent = null;
    if (project.meeting?.agent === id) project.meeting = null;
  }
  render(); updateActions();
}

function updateActions(message, error = false) {
  const n = differences().length;
  $('#discard').disabled = !n && !conflicted;
  $('#discard').textContent = conflicted ? 'Reload latest' : 'Discard';
  $('#review').disabled = !n || conflicted || editorError;
  $('#validate').disabled = conflicted || editorError;
  $('#notice').className = error ? 'error' : '';
  $('#notice').textContent = message || (editorError ? 'Correct invalid fields before saving.' : n ? n + ' unsaved ' + (n === 1 ? 'change' : 'changes') : 'No unsaved changes');
}

function field(label, object, key, { choices, multiline, changed, numeric, nullable } = {}) {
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
      choices || nullable ? input.value || null : input.value;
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
        field('Capability', job, 'kind', { choices: ['article', 'research', 'plan', 'code', 'review', 'docs'].map(kind => [kind, kind]) }),
        field('Additional instructions', job, 'instructions', { multiline: true }));
      more.open = open[routes.childElementCount] || false;
      const group = el('div', 'job',
        el('div', '', el('h3', '', title(key)), el('code', '', 'pam-job-' + key)),
        control, toggle(title(key), job), more, button('Remove job', () => { delete agent.jobs[key]; renderJobs(); updateActions(); }));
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
    section('Job routing', text('Use the label under each job name to route a Jira ticket.'), routes,
      button('Add job', () => {
        const key = prompt('Job identifier, for example research');
        if (key === null) return;
        if (!/^[a-z][a-z0-9_-]{0,47}$/.test(key) || Object.hasOwn(agent.jobs, key)) {
          updateActions('Choose a unique lowercase job identifier.', true); return;
        }
        agent.jobs[key] = { kind: 'research', instructions: 'Complete the assigned request using the supplied evidence.', enabled: true, model: null };
        renderJobs(); updateActions();
      })),
    section('Identity and capabilities',
      field('Jira account ID', agent, 'account_id'),
      field('Jira credential reference', agent, 'token_env'),
      field('Daily run limit', agent, 'daily_limit', { numeric: [1, 200] }),
      jsonField('Permissions', agent, 'permissions', []),
      text('Credentials are stored separately. Use github.publish only for agents authorized to publish branches and pull requests.'),
      button('Remove agent', () => removeAgent(id))));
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
      field('Provider', binding, 'provider', {
        choices: [['openai', 'OpenAI API'], ['anthropic', 'Anthropic API'], ['codex', 'Codex signed-in account']],
        changed: () => {
          if (binding.provider === 'codex') binding.token_env = null;
          else {
            binding.codex_home = null;
            if (!binding.token_env?.startsWith('PAM_' + binding.provider.toUpperCase() + '_')) {
              binding.token_env = 'PAM_' + binding.provider.toUpperCase() + '_KEY';
            }
          }
          render();
        },
      }),
      field('Provider model ID', binding, 'model'),
      field('Output token limit', binding, 'max_tokens', { numeric: [64, 65536] }),
      binding.provider === 'codex'
        ? field('Codex account directory (optional)', binding, 'codex_home', { nullable: true })
        : field('API credential reference', binding, 'token_env'),
      text(binding.provider === 'codex' ? 'Uses the configured Codex sign-in. No API fallback.' : 'Configure this model’s price in the budget before enabling metered generation.'),
      facts({ 'System default': alias === config.default_model ? 'Yes' : 'No' })),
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
    section(project.name || id, text('Edit all project integrations and schedules on the Configuration tab.'),
      facts({
        'Jira space': project.space, 'Cloud ID': project.cloud_id, 'Reviewer ID': project.reviewer_id,
        'Intake status': project.status, 'Task type ID': project.task_type_id,
        Agents: project.agents.map(key => config.agents[key]?.name || key).join(', '),
      }),
      field('Project name', project, 'name'),
      field('Jira cloud ID', project, 'cloud_id'),
      field('Jira space', project, 'space'),
      field('Human reviewer account ID', project, 'reviewer_id'),
      field('Task issue type ID', project, 'task_type_id'),
      field('Intake status', project, 'status'),
      field('Completed status', project, 'done_status'),
      field('Approval policy', project, 'approval_mode', { choices: [['task', 'Approve each task'], ['plan', 'Approve the plan once']] }),
      el('h3', '', 'Project agents'), roster(project),
      jsonField('Meeting settings', project, 'meeting', null),
      button('Remove project', () => { if (confirm('Remove this project from PAM?')) { delete config.projects[id]; render(); updateActions(); } })), ...cards);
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
    }), booleanField('Enable dispatch', config.runtime, 'dispatch'), el('div', 'grid limits',
      field('Retention (days)', config.runtime, 'retention_days', { numeric: [1, 90] }),
      field('Minimum free disk (MB)', config.runtime, 'min_free_mb', { numeric: [128, 10000000] }),
      field('Concurrent runs', config.runtime, 'max_concurrent', { numeric: [1, 8] }))),
    section('Recent runs', activity.length ? el('ol', '', ...activity) : text('No recent runs to display.')));
}

function configurationView() {
  const input = el('textarea', 'configuration');
  input.value = JSON.stringify(config, null, 2);
  input.spellcheck = false;
  input.setAttribute('aria-label', 'Complete PAM configuration as JSON');
  input.oninput = () => {
    try {
      const value = JSON.parse(input.value);
      if (!value || typeof value !== 'object' || Array.isArray(value)) throw Error();
      for (const key of ['agents', 'projects', 'models', 'runtime']) {
        if (!value[key] || typeof value[key] !== 'object' || Array.isArray(value[key])) throw Error();
      }
      config = value;
      editorError = false;
      input.setCustomValidity('');
      updateActions();
    } catch {
      editorError = true;
      input.setCustomValidity('Enter a configuration object with agents, projects, models and runtime.');
      updateActions('Enter valid configuration JSON before saving.', true);
    }
  };
  return section('Complete configuration',
    text('Add or edit agents, jobs, projects, models, schedules, budgets and repository settings. Credential values stay in the private credential store. Enter only their reference names here.'),
    text('Validate checks relationships and supported capabilities. Review changes shows additions and removals before saving.'), input);
}

function render() {
  $('#title').textContent = title(page);
  $('#refresh').hidden = page !== 'system';
  for (const button of document.querySelectorAll('nav button')) {
    button.setAttribute('aria-current', button.dataset.page === page ? 'page' : 'false');
  }
  const panel = $('#panel');
  if (page === 'configuration') { panel.replaceChildren(configurationView()); return; }
  if (page === 'system') {
    panel.replaceChildren(systemView());
    return;
  }
  const items = config[page];
  const view = { agents: agentView, models: modelView, projects: projectView }[page];
  const id = Object.hasOwn(items, picked[page]) ? picked[page] : Object.keys(items)[0];
  if (!id) {
    panel.replaceChildren(text('No ' + page + ' configured.'), button('Open configuration', () => { page = 'configuration'; render(); }));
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
  if (page === 'agents') list.append(button('Add agent', addAgent));
  else if (page === 'projects') list.append(button('Add project', addProject));
  else list.append(button('Add ' + page.slice(0, -1), () => { page = 'configuration'; render(); }));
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
  editorError = false;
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
  button.onclick = async () => {
    if (editorError) { updateActions('Correct invalid fields before changing tabs.', true); return; }
    if (page === 'configuration') {
      try { config = (await api('validate', { config, revision })).config; }
      catch (error) { updateActions(error.message, true); return; }
    }
    page = button.dataset.page;
    render();
    updateActions();
  };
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
    $('#validate').disabled = conflicted || editorError;
  }
};

const display = value => value === undefined ? '(absent)' : value === null ? 'Inherit' : typeof value === 'object' ? JSON.stringify(value, null, 2) : value === '' ? '(empty)' : String(value);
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
