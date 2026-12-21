# Personal-Automation-Machine
["Pam! Pam! Pam!"](https://www.youtube.com/watch?v=7AFPj9PZP8k) ~Michael Scott

PAM is a GPT assistant. It’s set up to act as a Jira user, providing tailored assistance through Jira comments. You can run PAM on its own or schedule it with Airflow.

## Built With

* [![Python][python-logo]][python-url]
* [![Airflow][Airflow-logo]][Airflow-url]

<p align="right">(<a href="#personal-automation-machine">back to top</a>)</p>

### Installation

1. Install the requirements from the project folder on Linux using Python 3.12 or newer.

   ```sh
   python3 -m venv .venv
   . .venv/bin/activate
   python -m pip install .
   ```

2. Make a private copy of [pam.example.yaml](pam.example.yaml) outside the repository.

   ```sh
   export PAM_CONFIG="$HOME/.config/pam/settings.yaml"
   install -d -m 700 "$(dirname "$PAM_CONFIG")"
   test -e "$PAM_CONFIG" || install -m 600 pam.example.yaml "$PAM_CONFIG"
   pam init
   ```

   Run `pam init` once with dispatch off to create or upgrade the journal (SQLite 3.35+). Keep one persistent state directory on the controller. If it goes missing, restore it from backup. Never schedule `pam init`.

   When you open a new terminal, activate `.venv` and set `PAM_CONFIG` again.

### Use

1. Create a [Jira](https://www.atlassian.com) user for each assistant. You can add more later.
2. Fill in the following details in `settings.yaml`.

   * the name and Jira account ID of each assistant
   * the prompt describing how you would like each assistant to interact and respond
   * the model IDs under `models` and the model to use for each job
   * your Jira Cloud ID, space key, statuses, task type ID and human reviewer’s account ID
   * which assistants work in each space (`agents: [editor]` for Kelly alone)

   In the example, Kelly uses `writing` for articles and `general` for market research. PAM checks the job’s model first, then the assistant’s model, then `default_model`.

3. Set your OpenAI and Jira tokens in the environment variables named by `token_env`. Kelly uses `PAM_OPENAI_KEY` and `PAM_JIRA_EDITOR`. Keep the tokens out of the file.
4. To edit your assistants in the browser, set `PAM_ADMIN_TOKEN` to a random value of at least 32 characters. Run `pam serve` and open [PAM settings](http://127.0.0.1:8090).

   <img width="800" alt="Kelly’s article and market research settings" src="assets/settings.png" />

5. Stop the settings server with `Ctrl+C` if you started it. Run `pam check` to validate your settings and `pam doctor` to confirm each assistant can be assigned tickets in Jira. When you’re ready, set `runtime.dispatch` to `true` in your private file.
6. Assign Kelly a `Ready` ticket labeled `pam-job-article`. Include the source text and links in the description. PAM doesn’t fetch the pages for you.
7. Run `pam tick`. Kelly will ask for approval in a Jira comment. The reviewer copies the exact `PAM RUN …` command into a new comment. Run `pam tick` again to have Kelly post her draft. The reviewer can withdraw approval with `PAM STOP` before that second run.

For code changes, configure the `site` repository in `settings.yaml` and assign the engineer a ticket with both `pam-job-implement` and `pam-repo-site` labels. Jira shows the alias. Use `pam show` from the Jira comment to check the files and revision locally before approving. If the revision changes or the request expires, add a new label such as `pam-attempt-2` to request fresh approval.

Run `pam show` again to read the review or inspect the proposed changes before opening a pull request. PAM never merges changes.

With Airflow, schedule `pam tick` to poll Jira and run `pam maintain` daily to clean up old runs. Check disk space and stalled jobs with `pam health` or the **System** tab. If you configure a monthly OpenAI budget in PAM, both show estimated spending and the remaining balance.

[python-logo]: https://www.python.org/static/community_logos/python-logo.png
[python-url]: https://www.python.org/
[airflow-logo]: https://upload.wikimedia.org/wikipedia/commons/thumb/d/de/AirflowLogo.png/440px-AirflowLogo.png
[airflow-url]: https://airflow.apache.org/
