# The part of the nginx site that is the same with and without HTTPS:
# how requests are passed to gunicorn (127.0.0.1:8000) and the login attempt limit.
# Installed by deploy/install_nginx_site.sh to /etc/nginx/snippets/pickandkeep_app.conf
# and included from inside the server { } block of the site file.

# Same as the app's MAX_CONTENT_LENGTH (200 MB). nginx default is 1 MB,
# which would reject almost every phone photo.
client_max_body_size 200M;

# No password at the entrance any more (12/08): the app has its own login
# (auth.py), so every visitor signs up and sees only their own photos.
# To close the whole site again, put these two lines back here
# (accounts: deploy/set_password.sh):
#     auth_basic "Pick & Keep";
#     auth_basic_user_file /etc/nginx/pickandkeep.htpasswd;

# Passed to gunicorn for every address below
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_read_timeout 120s;   # match gunicorn --timeout
proxy_send_timeout 120s;

location / {
    proxy_pass http://127.0.0.1:8000;
}

# Login and sign-up forms: the attempt limit (zone pk_forms, defined in the site file)
location = /login {
    limit_req zone=pk_forms burst=5 nodelay;
    limit_req_status 429;
    error_page 429 = @too_many;
    proxy_pass http://127.0.0.1:8000;
}
location = /signup {
    limit_req zone=pk_forms burst=5 nodelay;
    limit_req_status 429;
    error_page 429 = @too_many;
    proxy_pass http://127.0.0.1:8000;
}
location @too_many {
    default_type text/html;
    charset utf-8;
    return 429 '<!doctype html><meta charset="utf-8"><title>Pick &amp; Keep</title><p>시도가 너무 많아요. 1분쯤 뒤에 다시 해 주세요.</p><p><a href="/login">로그인 화면으로</a></p>';
}
