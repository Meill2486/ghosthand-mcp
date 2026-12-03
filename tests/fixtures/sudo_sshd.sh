# Invoked as PID 1 by the sudo test in fresh mount, PID and network namespaces.
set -eu
[ "$$" -eq 1 ]
ip link set lo up
mount -t tmpfs tmpfs /tmp
root=/tmp/root
mkdir -p "$root"
cd "$root"
mkdir -p usr proc etc/pam.d etc/ssh run/sshd dev var/log var/lib/sudo tmp work/logs
mount --bind /usr usr
mount -o remount,bind,ro usr
for link in bin sbin lib lib64; do ln -s "usr/$link" "$link"; done
mount -t proc proc proc
for node in null random urandom; do
    touch "dev/$node"
    mount --bind "/dev/$node" "dev/$node"
done
printf 'root:x:0:0::/:/bin/sh\nsshd:x:100:100::/run/sshd:/bin/false\nreview:x:1001:1001::/work:/bin/sh\n' > etc/passwd
printf 'root:x:0:\nsshd:x:100:\nreview:x:1001:\n' > etc/group
hash=$(printf '%s\n' 'synthetic-pam-test' | openssl passwd -6 -stdin)
printf 'root:!:20000:0:99999:7:::\nreview:%s:20000:0:99999:7:::\n' "$hash" > etc/shadow
chmod 600 etc/shadow
printf '127.0.0.1 localhost %s\n' "$(hostname)" > etc/hosts
printf 'auth required pam_unix.so\naccount required pam_permit.so\nsession required pam_permit.so\n' > etc/pam.d/sudo
printf 'Defaults !lecture,!use_pty,log_input,log_output,!compress_io,timestamp_type=global,iolog_dir="/work/logs",iolog_mode=0644\nreview ALL=(root) %s: ALL\n' "$2" > etc/sudoers
chmod 440 etc/sudoers
cp "$1/host" etc/ssh/host
chmod 600 etc/ssh/host
cp "$1/client.pub" etc/ssh/client.pub
chroot "$root" /usr/sbin/sshd -f /dev/null -h /etc/ssh/host \
    -o ListenAddress=127.0.0.1 -o AuthorizedKeysFile=/etc/ssh/client.pub \
    -o PasswordAuthentication=no -o 'Subsystem=sftp internal-sftp'
exec nc -q 0 127.0.0.1 22
