from colorama import Fore, init

# Initialize colorama
init(autoreset=True)

# Variable to control color logging
use_color = True


def enable_color_logging(enable: bool):
    global use_color
    use_color = enable


def write(message: str):
    try:
        print(message)
    except (OSError, ValueError):
        # A closed or unencodable log stream must not stop an MQTT worker.
        pass


def log_info(message: str):
    write(Fore.GREEN + message if use_color else message)


def log_warning(message: str):
    write(Fore.YELLOW + message if use_color else message)


def log_error(message: str):
    write(Fore.RED + message if use_color else message)
