# -*- mode: ruby -*-
# Local lab: the same two-node topology as the AWS deployment, in VirtualBox.
# Costs nothing. Needs ~4.5 GB free RAM and ~6 GB disk.
#
#   vagrant up            # creates both VMs
#   MODE=local SSH_KEY=~/.ssh/id_ed25519 ./scripts/deploy.sh
#
# Your SSH public key is installed for the "ubuntu" user on both VMs.

pubkey_file = File.expand_path(ENV["SSH_PUBKEY_FILE"] || "~/.ssh/id_ed25519.pub")
abort "SSH public key not found at #{pubkey_file} (create one with: ssh-keygen -t ed25519)" unless File.exist?(pubkey_file)
pubkey = File.read(pubkey_file).strip

MONITOR_IP  = "192.168.56.10"
WORKLOAD_IP = "192.168.56.11"

Vagrant.configure("2") do |config|
  config.vm.box = "ubuntu/jammy64"          # Ubuntu 22.04, same as the AWS AMI
  config.vm.box_check_update = false
  config.vm.synced_folder ".", "/vagrant", disabled: true

  nodes = {
    "monitor"  => { hostname: "autoheal-monitor",  ip: MONITOR_IP,  mem: 3072, cpus: 2, puppet: "127.0.0.1" },
    "workload" => { hostname: "autoheal-workload", ip: WORKLOAD_IP, mem: 1024, cpus: 1, puppet: MONITOR_IP },
  }

  nodes.each do |name, n|
    config.vm.define name do |node|
      node.vm.hostname = n[:hostname]
      node.vm.network "private_network", ip: n[:ip]
      node.vm.provider "virtualbox" do |vb|
        vb.name   = "autohealops-#{name}"
        vb.memory = n[:mem]
        vb.cpus   = n[:cpus]
      end

      # Equivalent of terraform/templates/user_data.sh.tftpl, plus the "ubuntu" admin user
      # (the AWS AMI has it by default; the Vagrant box uses "vagrant").
      node.vm.provision "shell", inline: <<~SHELL
        set -eux
        id ubuntu >/dev/null 2>&1 || useradd -m -s /bin/bash ubuntu
        echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-ubuntu && chmod 0440 /etc/sudoers.d/90-ubuntu
        install -d -m 0700 -o ubuntu -g ubuntu /home/ubuntu/.ssh
        echo '#{pubkey}' > /home/ubuntu/.ssh/authorized_keys
        chown ubuntu:ubuntu /home/ubuntu/.ssh/authorized_keys && chmod 0600 /home/ubuntu/.ssh/authorized_keys

        grep -q '#{n[:hostname]}' /etc/hosts || echo '127.0.1.1 #{n[:hostname]}' >> /etc/hosts
        sed -i '/[[:space:]]puppet$/d' /etc/hosts
        echo '#{n[:puppet]} puppet' >> /etc/hosts

        export DEBIAN_FRONTEND=noninteractive
        apt-get update -y
        apt-get install -y --no-install-recommends ca-certificates curl wget rsync python3 python3-apt chrony
        install -d /var/lib/autohealops /var/log/autohealops
        touch /var/lib/autohealops/bootstrap.done
      SHELL
    end
  end
end
