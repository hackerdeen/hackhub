import hackhub
from settings import MESSAGES_FILE


def next_message():
    with open(MESSAGES_FILE, encoding='utf-8') as messages:
        lines = messages.read().splitlines()
    if not lines:
        raise ValueError('The closing message list is empty')
    with open(MESSAGES_FILE, 'w', encoding='utf-8') as messages:
        messages.write('\n'.join(lines[1:] + lines[:1]) + '\n')
    return lines[0] + '\n'


def close_space():
    current = hackhub.Status()
    print("Open condition:", current.status['open'])
    if current.status['open']:
        print("Updating status...")
        hackhub.new_status(0, next_message(), 'hackhub')
        print("Done.")


if __name__ == "__main__":
    close_space()
