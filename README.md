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
   ```

### Use

1. Create a [Jira](https://www.atlassian.com) user for each assistant. You can add more later.
2. Fill in the following details in `settings.yaml`.

   * the name and Jira account ID of each assistant
   * the prompt describing how you would like each assistant to interact and respond
   * the model to use for each job
   * your Jira Cloud ID, space key, statuses, task type ID and human reviewer’s account ID
   * which assistants work in each space (`agents: [editor]` for Kelly alone)

3. Set your OpenAI and Jira tokens in the environment variables named by `token_env`. Keep the tokens out of the file.
4. To edit your assistants in the browser, set `PAM_ADMIN_TOKEN` to a random value of at least 32 characters. Run `pam serve` and open [PAM settings](http://127.0.0.1:8090).

   <img width="800" alt="Kelly’s article and market research settings" src="assets/settings.png" />

5. Stop the settings server with `Ctrl+C` if you started it. Run `pam check` and `pam doctor`, then set `runtime.dispatch` to `true` in your private file when you’re ready.
6. Assign a Jira ticket to an assistant’s Jira user. For example, assign Kelly a `Ready` ticket with the label `pam-job-article` and include the source material and links in the description.
7. Run `pam tick`. The reviewer copies the exact `PAM RUN …` command from the approval request into a Jira comment. Run `pam tick` again to have Kelly post her draft for review.

[python-logo]: https://www.python.org/static/community_logos/python-logo.png
[python-url]: https://www.python.org/
[airflow-logo]: https://upload.wikimedia.org/wikipedia/commons/thumb/d/de/AirflowLogo.png/440px-AirflowLogo.png
[airflow-url]: https://airflow.apache.org/
