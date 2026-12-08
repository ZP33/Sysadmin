Put the test users' PUBLIC keys here before running directory.yml:

    ssh-keygen -t ed25519 -N "" -f ~/.ssh/alice -C alice && cp ~/.ssh/alice.pub keys/alice.pub
    ssh-keygen -t ed25519 -N "" -f ~/.ssh/bob   -C bob   && cp ~/.ssh/bob.pub   keys/bob.pub
    ssh-keygen -t ed25519 -N "" -f ~/.ssh/carol -C carol && cp ~/.ssh/carol.pub keys/carol.pub

Never commit private keys.
