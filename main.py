import argparse
import logging
import re
import os
import shutil
import requests
import difflib
import yaml
from zipfile import ZipFile
from time import strftime, sleep
from tabulate import tabulate
from utils import zabbix_url, get_file, get_config_value, get_next_backup_id

import difflib
import itertools
from typing import List, Iterator




COMMANDS_LIST = [["help", "Show all commands"],
                 ["template list", "Show all templates and ID"],
                 ["template update", "Update one template"],
                 ["template update all", "Update all templates"],
                 ["template update existing", "Update only templates that are in Zabbix"],
                 ["template diff", "Show differences between downloaded and server templates"],
                 ["template update changed", "Interactively update templates with differences"],
                 ["template add missing", "Add only templates that are not in Zabbix"],
                 ["backup create","Create backup of one template"],
                 ["backup create all", "Create backup of all templates"],
                 ["backup list", "Show list of all backups"],
                 ["backup restore", "Restore selected backup"],
                 ["backup delete", "Delete selected backup"],
                 ["about", "About script"],
                 ["exit", "Close script"]]

SCRIPT_INFO = [["Version", "2.0.1"], ["Author", "Andrzej Pietryga"], ["Contact", "https://github.com/Udeus"],
               ["License", "GPL-3.0"], ["Repository", "https://github.com/Udeus/Zabbix-Update-All-Templates"]]

parser = argparse.ArgumentParser(description="Zabbix Update all templates | More info: https://github.com/Udeus/Zabbix-Update-All-Templates")
parser.add_argument("--url", type=str, help="Zabbix url address")
parser.add_argument("--token", type=str, help="API token")
parser.add_argument("--update", action="store_true", help="Update all templates")
parser.add_argument("--no-verify", action="store_true", help="Turn off verify SSL")
parser.add_argument("--no-backup", action="store_true", help="Skip backup before update all templates")
update_mode = parser.add_mutually_exclusive_group()
update_mode.add_argument("--only-existing", action="store_true", help="With --update, update only templates that are in Zabbix")
update_mode.add_argument("--only-missing", action="store_true", help="With --update, add only templates that are not in Zabbix")
args = parser.parse_args()

if (args.only_existing or args.only_missing) and not args.update:
    parser.error("--only-existing and --only-missing work only with --update")

logging.basicConfig(filename='actions.log', format="[%(asctime)s]%(message)s", datefmt="%Y-%m-%d %H:%M", level=logging.INFO, encoding='utf-8')

verify_ssl = not args.no_verify
zabbix_version = None

REQUEST_TIMEOUT = (10, 60)

if not verify_ssl:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

try:
    terminal_width = os.get_terminal_size().columns
except OSError:
    terminal_width = 80


api_url = zabbix_url(
    get_config_value(
        env_var='ZABBIX_URL',
        arg_value=args.url,
        input_prompt="Zabbix url address: "
    )
)


api_token = get_config_value(
    env_var='ZABBIX_API_TOKEN',
    arg_value=args.token,
    input_prompt="Zabbix API token: ",
    secret=True
)


def connect_api(method, params=None, api_header=False):
    api_date = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1}

    if zabbix_version in ('6.0', '6.2'):
        api_header = {'Content-Type': 'application/json-rpc'}
        api_date['auth'] = api_token
    elif not api_header:
        api_header = {'Authorization': 'Bearer ' + api_token, 'Content-Type': 'application/json-rpc'}

    response = requests.post(api_url, json=api_date, headers=api_header, verify=verify_ssl, timeout=REQUEST_TIMEOUT)

    try:
        data = response.json()
    except ValueError:
        logging.error(
            f"Non-JSON response from API "
            f"(status={response.status_code}): {response.text[:200]}"
        )
        raise RuntimeError(f"Zabbix API not found at {api_url} (HTTP {response.status_code}), check Zabbix url, e.g. http://192.168.1.10/zabbix")

    if 'error' in data:
        logging.error(f"API error: {data['error']}")
        raise RuntimeError(data['error'])

    if 'result' not in data:
        logging.error(f"Unexpected API response: {data}")
        raise RuntimeError("Missing result in API response")

    return data['result']


try:
    header = {'Content-Type': 'application/json-rpc'}

    api_version = connect_api("apiinfo.version", api_header=header)
    version_match = re.search(r"^(\d+)\.(\d+)", api_version)

    if not version_match:
        raise RuntimeError(f"Unknown Zabbix version: {api_version}")

    zabbix_version = f"{version_match.group(1)}.{version_match.group(2)}"

    if (int(version_match.group(1)), int(version_match.group(2))) < (6, 0):
        logging.error(f"Zabbix {api_version} is not supported")
        print(f"Zabbix {api_version} is not supported, script works with Zabbix 6.0 or newer")
        quit()

except requests.exceptions.SSLError as e:
    logging.error(f"Unexpected error: {e}")
    print(f"Error SSL: {e}")
    quit()

except requests.exceptions.RequestException as e:
    logging.error(f"Unexpected error: {e}")
    print(f"Error API: {e}")
    quit()

except Exception as e:
    logging.error(f"Unexpected error: {e}")
    print(f"Error: {e}")
    quit()


# Check API Token
try:
    header = {'Authorization': 'Bearer ' + api_token, 'Content-Type': 'application/json-rpc'}

    connect_api("token.get", {"output": "extend"}, header)

except Exception:
    logging.error("Error API: Correct your token")
    print("Error API: Correct your token")
    quit()


def get_templates():
    response = connect_api("template.get", {"output": ["name", "groupid"]})
    print(tabulate(response, headers="keys", tablefmt="psql"))


def create_one_backup():
    template_id = input("Template ID: ").strip()

    response = connect_api("template.get", {"output": ["name"], "templateids": template_id})

    if not response:
        print(f"Template with ID {template_id} not found. Use 'template list' to see available templates.")
        return

    template_name = response[0]['name']

    response = connect_api("configuration.export", {"options": {"templates": [template_id]}, "format": "yaml"})

    backup_id = get_next_backup_id()
    date_create = strftime("%d.%m.%Y")
    time_create = strftime("%H.%M")
    backup_path = f"backups/{backup_id}-{date_create}-{time_create}"
    os.makedirs(backup_path, exist_ok=True)

    with open(f'backups/{backup_id}-{date_create}-{time_create}/{template_name}.yaml', 'w', encoding='utf-8') as f:
        f.write(response)

    logging.info(f'[BACKUP] Backup {template_name} template created')

    print(f"Backup template {template_name} created")


def create_backups():
    resp_template_list = connect_api("template.get", {"output": ["name", "groupid"]})

    template_number = 1
    list_length = len(resp_template_list)

    backup_id = get_next_backup_id()
    date_create = strftime("%d.%m.%Y")
    time_create = strftime("%H.%M")
    backup_path = f"backups/{backup_id}-{date_create}-{time_create}"
    os.makedirs(backup_path, exist_ok=True)

    for item in resp_template_list:
        template_id = item['templateid']
        template_name = item['name']

        response = connect_api("configuration.export", {"options": {"templates": [template_id]}, "format": "yaml"})

        print(f'{template_number}/{list_length}')
        template_number += 1

        with open(f'backups/{backup_id}-{date_create}-{time_create}/{template_name}.yaml', 'w', encoding='utf-8') as f:
            f.write(response)

    logging.info(f'[BACKUP] All backups created')
    print('All backups created')


def list_backups():
    if not os.path.exists("backups"):
        print("No backups found")
        return

    backups_list = []
    for backup_dir in sorted(os.listdir("backups")):
        backup_path = os.path.join("backups", backup_dir)
        if os.path.isdir(backup_path):
            try:
                id_date_time = backup_dir.split('-')
                if len(id_date_time) == 3:
                    backup_id = id_date_time[0]
                    date = id_date_time[1]
                    time = id_date_time[2]

                    templates_count = len([f for f in os.listdir(backup_path) if f.endswith('.yaml')])
                    backups_list.append([backup_id, date, time, templates_count])
            except:
                continue

    if not backups_list:
        print("No backups found")
    else:
        print(tabulate(backups_list, headers=["ID", "Date", "Time", "Templates count"], tablefmt="psql"))


def delete_backup():
    list_backups()

    if not os.path.exists("backups"):
        return

    backup_id = input("Enter backup ID to delete: ")

    backup_to_delete = None
    for backup_dir in os.listdir("backups"):
        if backup_dir.startswith(f"{backup_id}-"):
            backup_to_delete = backup_dir
            break

    if backup_to_delete is None:
        print(f"Backup with ID {backup_id} not found. Use 'backup list' to see available backups.")
        return

    confirmation = input(f"Are you sure you want to delete backup {backup_to_delete}? (yes/no): ").strip().lower()

    if confirmation.lower() == 'yes':
        try:
            backup_path = os.path.join("backups", backup_to_delete)
            shutil.rmtree(backup_path)
            print(f"Backup {backup_to_delete} has been deleted")
            logging.info(f'[BACKUP] Deleted backup {backup_to_delete}')
        except Exception as e:
            print(f"Error occurred while deleting backup: {e}")
            logging.error(f'[BACKUP] Error deleting backup {backup_to_delete}: {e}')
    else:
        print("Backup deletion cancelled")


def restore_backup():
    list_backups()

    if not os.path.exists("backups"):
        return

    backup_id = input("Enter backup ID to restore: ")

    backup_to_restore = None
    for backup_dir in os.listdir("backups"):
        if backup_dir.startswith(f"{backup_id}-"):
            backup_to_restore = backup_dir
            break

    if backup_to_restore is None:
        print(f"Backup with ID {backup_id} not found. Use 'backup list' to see available backups.")
        return

    backup_path = os.path.join("backups", backup_to_restore)
    if not os.path.exists(backup_path):
        print(f"Backup directory does not exist: {backup_path}")
        return

    confirmation = input(f"Are you sure you want to restore backup {backup_to_restore}? (yes/no): ").strip().lower()

    if confirmation.lower() == 'yes':
        try:
            for file in os.listdir(backup_path):
                if file.endswith('.yaml'):
                    template_file = os.path.join(backup_path, file)
                    update_template(template_file)
                    print(f"Restored template: {file}")

            print(f"Successfully restored backup {backup_to_restore}")
            logging.info(f'[BACKUP] Restored backup {backup_to_restore}')
        except Exception as e:
            print(f"Error occurred while restoring backup: {e}")
            logging.error(f'[BACKUP] Error restoring backup {backup_to_restore}: {e}')
    else:
        print("Backup restoration cancelled")


def get_template_import_rules(update_linkage=False):
    rules = {
        "templates": {"createMissing": True, "updateExisting": True},
        "templateDashboards": {"createMissing": True, "updateExisting": True, "deleteMissing": True},
        "templateLinkage": {"createMissing": True},
        "items": {"createMissing": True, "updateExisting": True, "deleteMissing": True},
        "discoveryRules": {"createMissing": True, "updateExisting": True, "deleteMissing": True},
        "triggers": {"createMissing": True, "updateExisting": True, "deleteMissing": True},
        "graphs": {"createMissing": True, "updateExisting": True, "deleteMissing": True},
        "httptests": {"createMissing": True, "updateExisting": True, "deleteMissing": True},
        "valueMaps": {"createMissing": True, "updateExisting": True}
    }

    if update_linkage:
        rules["templateLinkage"]["deleteMissing"] = True

    if zabbix_version == '6.0':
        rules["groups"] = {"createMissing": True}
    else:
        rules["template_groups"] = {"createMissing": True, "updateExisting": True}
        rules["host_groups"] = {"createMissing": True}

    return rules


def update_template_content(data_file, update_linkage=False):
    rules = get_template_import_rules(update_linkage)
    connect_api("configuration.import", {"format": "yaml", "rules": rules, "source": data_file})


def update_template(filename):
    print(f'Update: {filename}')
    data_file = get_file(filename)
    update_template_content(data_file)


def template_sources():
    branch = f"release/{zabbix_version}"
    return [
        ("git.zabbix.com", f"https://git.zabbix.com/rest/api/latest/projects/ZBX/repos/zabbix/archive?at=refs%2Fheads%2F{branch.replace('/', '%2F')}&format=zip&path=templates"),
        ("github.com", f"https://codeload.github.com/zabbix/zabbix/zip/refs/heads/{branch}"),
    ]


def download_file(url, source_name, filename):
    for attempt in range(3):
        response = requests.get(url, stream=True, timeout=REQUEST_TIMEOUT)

        if response.status_code == 429 and attempt < 2:
            print(f'Too many requests to {source_name}, next try in 30 seconds')
            sleep(30)
            continue

        response.raise_for_status()
        break

    with open(filename, 'wb') as f:
        for chunk in response.iter_content(chunk_size=8192):
            f.write(chunk)


def extract_templates(filename):
    # git.zabbix.com archive has templates/ in root, GitHub archive has <repo>-<branch>/templates/
    with ZipFile(filename, 'r') as zip_ref:
        members = [name for name in zip_ref.namelist() if 'templates' in name.split('/')[:2]]
        if not members:
            raise RuntimeError("no templates in downloaded archive")
        zip_ref.extractall("tmp/", members)

    parts = members[0].split('/')
    templates_dir = os.path.join("tmp", *parts[:parts.index('templates') + 1])
    shutil.move(templates_dir, "templates")


def download_templates():
    print(f'Downloading all templates for Zabbix {zabbix_version}')

    name_zip_file = "zabbix.zip"
    shutil.rmtree("templates", ignore_errors=True)

    for source_name, url in template_sources():
        try:
            print(f'Downloading from {source_name}...')
            download_file(url, source_name, name_zip_file)
            extract_templates(name_zip_file)
            logging.info(f'[TEMPLATE] Templates downloaded from {source_name}')
            print("Templates downloaded successfully")
            return
        except Exception as e:
            logging.error(f"Error downloading templates from {source_name}: {e}")
            print(f"Download from {source_name} failed: {e}")
            shutil.rmtree("templates", ignore_errors=True)
        finally:
            shutil.rmtree("tmp", ignore_errors=True)
            if os.path.exists(name_zip_file):
                os.remove(name_zip_file)


def check_templates():
    if not os.path.exists('templates'):
        download_templates()

    if not os.path.exists('templates'):
        logging.error('[TEMPLATE] Templates are not downloaded')
        print('Templates are not downloaded, try again later')
        return False

    return True


def get_template_names(filename):
    content = get_file(filename)
    return [name.strip("'") for name in re.findall(r"^      template: (.+)$", content, re.M)]


def get_template_data(content, template_name):
    document = yaml.safe_load(content) if isinstance(content, str) else content
    templates = document.get("zabbix_export", {}).get("templates", []) if document else []

    for template in templates:
        if template.get("template") == template_name:
            return template

    return None


def compare_templates(downloaded, current):
    class Sdiffer:
        def __init__(self, max_width: int = 80, context: int = 3):
            self._col_width = (max_width - 3) // 2
            self._context = context
            assert self._col_width > 0

        def _fit(self, s: str) -> str:
            s = s.rstrip()[:self._col_width]
            return f"{s:<{self._col_width}}"

        def sdiff(self, a: List[str], b: List[str]) -> Iterator[str]:
            matcher = difflib.SequenceMatcher(None, a, b)

            for group in matcher.get_grouped_opcodes(self._context):
                for tag, i1, i2, j1, j2 in group:
                    left_lines = a[i1:i2]
                    right_lines = b[j1:j2]

                    if tag == "equal":
                        for offset, (left, right) in enumerate(
                            zip(left_lines, right_lines)
                        ):
                            line_a = i1 + offset + 1
                            line_b = j1 + offset + 1
                            yield (
                                f"{line_a:>5} {self._fit(left)}   "
                                f"{line_b:>5} {self._fit(right)}"
                            )

                    else:
                        for offset, (left, right) in enumerate(
                            itertools.zip_longest(
                                left_lines, right_lines, fillvalue=""
                            )
                        ):
                            line_a = i1 + offset + 1 if offset < len(left_lines) else ""
                            line_b = j1 + offset + 1 if offset < len(right_lines) else ""

                            marker = {
                                "replace": "|",
                                "delete": "<",
                                "insert": ">",
                            }[tag]

                            yield (
                                f"{str(line_a):>5} {self._fit(left)} "
                                f"{marker} "
                                f"{str(line_b):>5} {self._fit(right)}"
                            )

                yield ""  # Separate distinct change groups

        def print_sdiff(self, a: List[str], b: List[str]) -> None:
            print("\n".join(self.sdiff(a, b)))


    downloaded = dict(downloaded)
    current = dict(current)

    # Parent-template order is not significant, so avoid reporting order-only changes.
    for template in (downloaded, current):
        if isinstance(template.get("templates"), list):
            template["templates"] = sorted(
                template["templates"],
                key=lambda item: str(item.get("name", item.get("template", ""))).lower()
            )

    downloaded_yaml = yaml.safe_dump(downloaded, sort_keys=True, allow_unicode=True)
    current_yaml = yaml.safe_dump(current, sort_keys=True, allow_unicode=True)

    if downloaded_yaml == current_yaml:
        return None

    sd = Sdiffer(200)
    return "\n".join(sd.sdiff(current_yaml.splitlines(keepends=True), downloaded_yaml.splitlines(keepends=True)))



def get_changed_templates():
    if not check_templates():
        return []

    server_templates = connect_api("template.get", {"output": ["templateid", "host"]})
    server_by_name = {template["host"]: template["templateid"] for template in server_templates}
    changed = []

    for root, dirs, files in os.walk("templates"):
        for file in files:
            if not file.endswith(".yaml"):
                continue

            filename = os.path.join(root, file)
            print(f"Checking {filename}...")

            try:
                content = get_file(filename)
                document = yaml.safe_load(content) or {}
                downloaded_templates = document.get("zabbix_export", {}).get("templates", [])

                for downloaded in downloaded_templates:
                    template_name = downloaded.get("template")
                    template_id = server_by_name.get(template_name)

                    # Ignore downloaded templates that are not present on the server.
                    if not template_id:
                        continue

                    current_content = connect_api(
                        "configuration.export",
                        {"options": {"templates": [template_id]}, "format": "yaml"}
                    )
                    current = get_template_data(current_content, template_name)

                    if current is None:
                        raise RuntimeError(
                            f"Template {template_name} was not found in its server export"
                        )

                    diff = compare_templates(downloaded, current)
                    if diff:
                        changed.append({
                            "name": template_name,
                            "templateid": template_id,
                            "filename": filename,
                            "downloaded": downloaded,
                            "diff": diff
                        })

            except Exception as e:
                logging.error(f"[TEMPLATE] Error comparing {filename}: {e}")
                print(f"Error comparing {filename}: {e}")

    return changed


def show_template_differences():
    changed = get_changed_templates()

    if not changed:
        print("No template differences found")
        return

    print(f"Templates with differences: {len(changed)}")

    for template in changed:
        print(f"\n{'=' * terminal_width}")
        print(template["name"])
        print("=" * terminal_width)
        print(template["diff"], end="")


def get_template_dependencies(template_id, templates):
    by_id = {template["templateid"]: template for template in templates}
    children = {}

    for template in templates:
        for parent in template.get("parentTemplates", []):
            children.setdefault(parent["templateid"], []).append(template["templateid"])

    queue = [(template_id, [])]
    visited = set()
    affected_hosts = {}
    affected_templates = {}

    while queue:
        current_id, chain = queue.pop(0)

        if current_id in visited:
            continue

        visited.add(current_id)
        current = by_id.get(current_id)

        if not current:
            continue

        current_chain = chain + [current["name"]]

        if current_id != template_id:
            affected_templates[current_id] = (current["name"], current_chain)

        for host in current.get("hosts", []):
            affected_hosts[host["hostid"]] = (host["name"], current_chain)

        for child_id in children.get(current_id, []):
            queue.append((child_id, current_chain))

    return affected_templates, affected_hosts


def print_template_dependencies(template_id, templates):
    dependent_templates, affected_hosts = get_template_dependencies(template_id, templates)

    print("\n  Dependent templates:")
    if dependent_templates:
        for name, chain in sorted(
            dependent_templates.values(), key=lambda item: item[0].lower()
        ):
            print(f"    {name}")
            print(f"      via: {' -> '.join(chain)}")
    else:
        print("    None")

    print("\n  Affected hosts:")
    if affected_hosts:
        for name, chain in sorted(
            affected_hosts.values(), key=lambda item: item[0].lower()
        ):
            print(f"    {name}")
            if len(chain) > 1:
                print(f"      via: {' -> '.join(chain)}")
            else:
                print("      direct assignment")
    else:
        print("    None")


def update_changed_templates():
    changed = get_changed_templates()

    if not changed:
        print("No template differences found")
        return

    print(f"Templates with differences: {len(changed)}")

    if not args.no_backup:
        print("\nCreating backup of all templates before update")
        create_backups()

    templates = connect_api(
        "template.get",
        {
            "output": ["templateid", "host", "name"],
            "selectParentTemplates": ["templateid", "name"],
            "selectHosts": ["hostid", "name"]
        }
    )

    updated = 0
    skipped = 0

    for template in changed:
        print(f"\n{'=' * terminal_width}")
        print(template["name"])
        print("=" * terminal_width)
        print(template["diff"], end="")

        print_template_dependencies(template["templateid"], templates)

        while True:
            choice = input("\nUpdate this template? [y/N/q]: ").strip().lower()
            if choice in ("y", "n", "q", ""):
                break
            print("Please enter y, n or q")

        if choice == "q":
            print("Update cancelled")
            break

        if choice != "y":
            skipped += 1
            continue

        try:
            document = yaml.safe_load(get_file(template["filename"])) or {}
            export = document.get("zabbix_export", {})
            export["templates"] = [template["downloaded"]]

            data_file = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
            update_template_content(data_file, update_linkage=True)

            updated += 1
            logging.info(f'[TEMPLATE] Updated template {template["name"]}')
            print(f'Updated template {template["name"]}')

        except Exception as e:
            logging.error(f'[TEMPLATE] Error updating {template["name"]}: {e}')
            print(f'Error updating {template["name"]}: {e}')

    print(f"\nTemplates updated: {updated}, skipped: {skipped}")


def update_all_template(mode=None):
    if not check_templates():
        return

    if mode != 'missing' and not args.no_backup:
        print('Creating backup of all templates before update')
        create_backups()

    zabbix_templates = [item['host'] for item in connect_api("template.get", {"output": ["host"]})]

    updated = 0
    skipped = 0
    errors = 0
    for root, dirs, files in os.walk('templates'):
        for file in files:
            if file.endswith('.yaml'):
                template_file = os.path.join(root, file)
                try:
                    template_names = get_template_names(template_file)
                    if not template_names:
                        continue

                    if mode:
                        template_exists = any(name in zabbix_templates for name in template_names)
                        if (mode == 'missing' and template_exists) or (mode == 'existing' and not template_exists):
                            skipped += 1
                            continue

                    update_template(template_file)
                    updated += 1
                except Exception as e:
                    errors += 1
                    logging.error(f'[TEMPLATE] Error updating {template_file}: {e}')
                    print(f'Error updating {template_file}: {e}')

    logging.info(f'[TEMPLATE] Updated templates: {updated}, skipped: {skipped}, errors: {errors}')
    print(f'Templates updated: {updated}, skipped: {skipped}, errors: {errors}')


def update_existing_templates():
    update_all_template('existing')


def add_missing_templates():
    update_all_template('missing')


def update_one_template():
    if not check_templates():
        return

    template_name = input("Template Name: ").strip()
    found = False

    for root, dirs, files in os.walk('templates'):
        for file in files:
            if file.endswith('.yaml'):
                file_path = os.path.join(root, file)
                try:
                    with open(file_path, 'r', encoding='utf-8') as file:
                        content = file.read()

                    for technical_name, visible_name in re.findall(r"^      template: (.+)\n      name: (.+)$", content, re.M):
                        if template_name in (technical_name.strip("'"), visible_name.strip("'")):
                            found = True
                            update_template(file_path)
                            logging.info(f'[TEMPLATE] Updated template {template_name}')
                            print(f'Updated template {template_name}')
                            break
                except Exception as e:
                    logging.error(f"Unexpected error: {e}")
                    print(f"Error file {file_path}: {e}")

    if not found:
        print(f"Template {template_name} not found in downloaded templates")


def help_command():
    print(tabulate(COMMANDS_LIST, headers=["Command", "Description"], tablefmt="psql"))
    print("How to use: https://github.com/Udeus/Zabbix-Update-All-Templates")


def print_about():
    print(tabulate(SCRIPT_INFO, tablefmt="psql"))


def exit_script():
    print("Closing the script...")
    if os.path.exists("templates"):
        shutil.rmtree("templates")
    quit()


commands = {'help': help_command,
            'template list': get_templates,
            'template update': update_one_template,
            'template update all': update_all_template,
            'template update existing': update_existing_templates,
            'template diff': show_template_differences,
            'template update changed': update_changed_templates,
            'template add missing': add_missing_templates,
            'backup create': create_one_backup,
            'backup create all': create_backups,
            'backup list': list_backups,
            'backup restore': restore_backup,
            'backup delete': delete_backup,
            'about': print_about,
            'exit': exit_script}


def execute_command():
    command = input("Command: ").strip().lower()
    action = commands.get(command)
    if action:
        try:
            action()
        except Exception as e:
            logging.error(f"Error command '{command}': {e}")
            print(f"Error: {e}")
    else:
        print("Command not found. Type 'help' to see available commands.")


if api_token and api_url:
    help_command()

    if args.update:
        if not check_templates():
            quit(1)
        if args.only_existing:
            update_existing_templates()
        elif args.only_missing:
            add_missing_templates()
        else:
            update_all_template()
        quit()
    while True:
        try:
            execute_command()
        except (KeyboardInterrupt, EOFError):
            print()
            exit_script()
