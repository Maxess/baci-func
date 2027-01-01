package webserver

import (
	"encoding/base64"
	"errors"
	"fmt"
	"mime"
	"os"
	"reflect"
	"strings"
	"sync"
	"time"

	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"

	"github.com/golang-jwt/jwt/v5"

	"github.com/jech/galene/group"
	"github.com/jech/galene/token"
)

var setupOnce sync.Once

func setup() {
	setupOnce.Do(func() {
		Insecure = true
		StaticRoot = os.TempDir()
		err := Serve("localhost:1234", "")
		if err != nil {
			panic("could not start server")
		}
	})
}

func setupTest(dir, datadir string) error {
	setup()

	group.Directory = dir
	group.DataDirectory = datadir
	config := `{
    "writableGroups": true,
    "users": {
        "root": {
            "password": "pw",
            "permissions": "admin"
        }
    }
}`
	f, err := os.Create(filepath.Join(group.DataDirectory, "config.json"))
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = f.WriteString(config)
	if err != nil {
		return err
	}

	token.SetStatefulFilename(filepath.Join(datadir, "tokens.jsonl"))
	return nil
}

func marshalToString(v any) string {
	buf, err := json.Marshal(v)
	if err != nil {
		return ""
	}
	return string(buf)
}

func TestApi(t *testing.T) {
	err := setupTest(t.TempDir(), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}

	client := http.Client{}

	do := func(method, path, ctype, im, inm, body string) (*http.Response, error) {
		req, err := http.NewRequest(method,
			"http://localhost:1234"+path,
			strings.NewReader(body),
		)
		if err != nil {
			return nil, err
		}
		if ctype != "" {
			req.Header.Set("Content-Type", ctype)
		}
		if im != "" {
			req.Header.Set("If-Match", im)
		}
		if inm != "" {
			req.Header.Set("If-None-Match", inm)
		}
		req.SetBasicAuth("root", "pw")
		return client.Do(req)
	}

	getJSON := func(path string, value any) error {
		resp, err := do("GET", path, "", "", "", "")
		if err != nil {
			return err
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			return fmt.Errorf("Status is %v", resp.StatusCode)
		}
		ctype, _, err :=
			mime.ParseMediaType(resp.Header.Get("Content-Type"))
		if err != nil || !strings.EqualFold(ctype, "application/json") {
			return errors.New("Unexpected content-type")
		}
		d := json.NewDecoder(resp.Body)
		return d.Decode(value)
	}

	var groups []string
	err = getJSON("/galene-api/v0/.groups/", &groups)
	if err != nil || len(groups) != 0 {
		t.Errorf("Get groups: %v", err)
	}

	resp, err := do("PUT", "/galene-api/v0/.groups/test/",
		"application/json", "\"foo\"", "",
		"{}")
	if err != nil || resp.StatusCode != http.StatusPreconditionFailed {
		t.Errorf("Create group (bad ETag): %v %v", err, resp.StatusCode)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/",
		"text/plain", "", "",
		"Hello, world!")
	if err != nil || resp.StatusCode != http.StatusUnsupportedMediaType {
		t.Errorf("Create group (bad content-type): %v %v",
			err, resp.StatusCode)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/",
		"application/json", "", "*",
		"{}")
	if err != nil || resp.StatusCode != http.StatusCreated {
		t.Errorf("Create group: %v %v", err, resp.StatusCode)
	}

	var desc *group.Description
	err = getJSON("/galene-api/v0/.groups/test/", &desc)
	if err != nil || len(desc.Users) != 0 {
		t.Errorf("Get group: %v", err)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/",
		"application/json", "", "*",
		"{}")
	if err != nil || resp.StatusCode != http.StatusPreconditionFailed {
		t.Errorf("Create group (bad ETag): %v %v", err, resp.StatusCode)
	}

	resp, err = do("DELETE", "/galene-api/v0/.groups/test/",
		"", "", "*", "")
	if err != nil || resp.StatusCode != http.StatusPreconditionFailed {
		t.Errorf("Delete group (bad ETag): %v %v", err, resp.StatusCode)
	}

	err = getJSON("/galene-api/v0/.groups/", &groups)
	if err != nil || len(groups) != 1 || groups[0] != "test" {
		t.Errorf("Get groups: %v %v", err, groups)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/.keys",
		"application/jwk-set+json", "", "",
		`{"keys": [{
                            "kty": "oct", "alg": "HS256",
                            "k": "4S9YZLHK1traIaXQooCnPfBw_yR8j9VEPaAMWAog_YQ"
                 }]}`)
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Set key: %v %v", err, resp.StatusCode)
	}

	err = getJSON("/galene-api/v0/.groups/test/.users/", &groups)
	if err != nil || len(groups) != 0 {
		t.Errorf("Get users: %v", err)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/.users/jch",
		"text/plain", "", "*",
		`hello, world!`)
	if err != nil || resp.StatusCode != http.StatusUnsupportedMediaType {
		t.Errorf("Create user (bad content-type): %v %v",
			err, resp.StatusCode)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/.users/jch",
		"application/json", "", "*",
		`{"permissions": "present"}`)
	if err != nil || resp.StatusCode != http.StatusCreated {
		t.Errorf("Create user: %v %v", err, resp.StatusCode)
	}

	var users []string
	err = getJSON("/galene-api/v0/.groups/test/.users/", &users)
	if err != nil || len(users) != 1 || users[0] != "jch" {
		t.Errorf("Get users: %v %v", err, users)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/.users/jch",
		"application/json", "", "*",
		`{"permissions": "present"}`)
	if err != nil || resp.StatusCode != http.StatusPreconditionFailed {
		t.Errorf("Create user (bad ETag): %v %v", err, resp.StatusCode)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/.users/jch/.password",
		"application/json", "", "",
		`"toto"`)
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Set password (PUT): %v %v", err, resp.StatusCode)
	}

	resp, err = do("POST", "/galene-api/v0/.groups/test/.users/jch/.password",
		"text/plain", "", "",
		`toto`)
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Set password (POST): %v %v", err, resp.StatusCode)
	}

	var user group.UserDescription
	err = getJSON("/galene-api/v0/.groups/test/.users/jch", &user)
	if err != nil {
		t.Errorf("Get user: %v", err)
	}
	if user.Password.Type != "" && user.Password.Key != nil {
		t.Errorf("User not sanitised properly")
	}

	desc, err = group.GetDescription("test")
	if err != nil {
		t.Errorf("GetDescription: %v", err)
	}

	if len(desc.Users) != 1 {
		t.Errorf("Users: %#v", desc.Users)
	}

	if desc.Users["jch"].Password.Type != "bcrypt" {
		t.Errorf("Password.Type: %v", desc.Users["jch"].Password.Type)
	}

	resp, err = do("DELETE", "/galene-api/v0/.groups/test/.users/jch",
		"", "", "", "")
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Delete group: %v %v", err, resp.StatusCode)
	}

	desc, err = group.GetDescription("test")
	if err != nil {
		t.Errorf("GetDescription: %v", err)
	}

	if len(desc.Users) != 0 {
		t.Errorf("Users (after delete): %#v", desc.Users)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test/.wildcard-user",
		"application/json", "", "*",
		`{"permissions": "present"}`)
	if err != nil || resp.StatusCode != http.StatusCreated {
		t.Errorf("Create wildcard user: %v %v", err, resp.StatusCode)
	}

	err = getJSON("/galene-api/v0/.groups/test/.wildcard-user", &user)
	if err != nil {
		t.Errorf("Get wildcard user: %v", err)
	}

	desc, err = group.GetDescription("test")
	if err != nil {
		t.Errorf("GetDescription: %v", err)
	}

	if !reflect.DeepEqual(user, *desc.WildcardUser) {
		t.Errorf("Got %v, expected %v", desc.WildcardUser, user)
	}

	resp, err = do("DELETE", "/galene-api/v0/.groups/test/.wildcard-user",
		"", "", "", "")
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Delete wildcard user: %v %v", err, resp.StatusCode)
	}

	desc, err = group.GetDescription("test")
	if err != nil {
		t.Errorf("GetDescription: %v", err)
	}

	if desc.WildcardUser != nil {
		t.Errorf("Got %v, expected nil", desc.WildcardUser)
	}

	if len(desc.AuthKeys) != 1 {
		t.Errorf("Keys: %v", len(desc.AuthKeys))
	}

	resp, err = do("POST", "/galene-api/v0/.groups/test/.tokens/",
		"application/json", "", "", `{"group":"bad"}`)
	if err != nil || resp.StatusCode != http.StatusBadRequest {
		t.Errorf("Create token (bad group): %v %v", err, resp.StatusCode)
	}

	resp, err = do("POST", "/galene-api/v0/.groups/test/.tokens/",
		"application/json", "", "", "{}")
	if err != nil || resp.StatusCode != http.StatusCreated {
		t.Errorf("Create token: %v %v", err, resp.StatusCode)
	}

	resp, err = do("POST", "/galene-api/v0/.groups/.tokens/",
		"application/json", "", "", "{\"includeSubgroups\": true}")
	if err != nil || resp.StatusCode != http.StatusCreated {
		t.Errorf("Create global token: %v %v", err, resp.StatusCode)
	}

	var toknames []string
	err = getJSON("/galene-api/v0/.groups/test/.tokens/", &toknames)
	if err != nil || len(toknames) != 1 {
		t.Errorf("Get tokens: %v %v", err, toknames)
	}
	tokname := toknames[0]

	var globalToknames []string
	err = getJSON("/galene-api/v0/.groups/test/.tokens/", &globalToknames)
	if err != nil || len(globalToknames) != 1 {
		t.Errorf("Get global tokens: %v %v", err, globalToknames)
	}

	tokens, etag, err := token.List("test")
	if err != nil || len(tokens) != 1 || tokens[0].Token != tokname {
		t.Errorf("token.List: %v %v", tokens, err)
	}

	tokenpath := "/galene-api/v0/.groups/test/.tokens/" + tokname
	var tok token.Stateful
	err = getJSON(tokenpath, &tok)
	if err != nil {
		t.Errorf("Get token: %v %v", err, resp.StatusCode)
	}

	if tok.Token != "" || tok.Group != "" {
		t.Errorf("Get token: %v %v", tok.Token, tok.Group)
	}

	e := time.Now().Add(time.Hour)
	tok.Expires = &e
	resp, err = do("PUT", tokenpath,
		"application/json", etag, "", marshalToString(tok))
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Update token: %v %v", err, resp.StatusCode)
	}

	tok.Token = tokens[0].Token
	resp, err = do("PUT", tokenpath,
		"application/json", "", "", marshalToString(tok))
	if err != nil || resp.StatusCode != http.StatusBadRequest {
		t.Errorf("Update token with name: %v %v", err, resp.StatusCode)
	}

	tok.Token = ""
	tok.Group = "test"
	resp, err = do("PUT", tokenpath,
		"application/json", "", "", marshalToString(tok))
	if err != nil || resp.StatusCode != http.StatusBadRequest {
		t.Errorf("Update token with group: %v %v", err, resp.StatusCode)
	}

	err = getJSON(tokenpath, &tok)
	if err != nil || !tok.Expires.Equal(e) {
		t.Errorf("Got %v, expected %v (%v)", tok.Expires, e, err)
	}

	resp, err = do("PUT", "/galene-api/v0/.groups/test2",
		"application/json", "", "*", "{}")
	if err != nil || resp.StatusCode != http.StatusCreated {
		t.Errorf("Create test2: %v %v", err, resp.StatusCode)
	}

	tokenpath2 := "/galene-api/v0/.groups/test2/.tokens/" + tokname
	resp, err = do("GET", tokenpath2, "", "", "", "")
	if err != nil || resp.StatusCode != http.StatusNotFound {
		t.Errorf("Get token in bad group: %v %v", err, resp.StatusCode)
	}

	resp, err = do("PUT", tokenpath2,
		"application/json", "", "", "{}")
	if err != nil || resp.StatusCode != http.StatusConflict {
		t.Errorf("Put token in bad group: %v %v", err, resp.StatusCode)
	}

	resp, err = do("DELETE", tokenpath, "", "", "", "")
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Update token: %v %v", err, resp.StatusCode)
	}
	tokens, etag, err = token.List("test")
	if err != nil || len(tokens) != 0 {
		t.Errorf("Token list: %v %v", tokens, err)
	}

	resp, err = do("DELETE", "/galene-api/v0/.groups/test/.keys",
		"", "", "", "")
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Delete keys: %v %v", err, resp.StatusCode)
	}

	resp, err = do("DELETE", "/galene-api/v0/.groups/test/",
		"", "", "", "")
	if err != nil || resp.StatusCode != http.StatusNoContent {
		t.Errorf("Delete group: %v %v", err, resp.StatusCode)
	}

	_, err = group.GetDescription("test")
	if !errors.Is(err, os.ErrNotExist) {
		t.Errorf("Group exists after delete")
	}
}

func TestApiBadAuth(t *testing.T) {
	err := setupTest(t.TempDir(), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}

	client := http.Client{}

	do := func(method, path string) {
		req, err := http.NewRequest(method,
			"http://localhost:1234"+path,
			nil)
		if err != nil {
			t.Errorf("New request: %v", err)
			return
		}
		req.SetBasicAuth("root", "badpw")
		resp, err := client.Do(req)
		if err != nil {
			t.Errorf("%v %v: %v", method, path, err)
			return
		}
		if resp.StatusCode != http.StatusUnauthorized {
			t.Errorf("%v %v: %v", method, path, resp.StatusCode)
		}
	}

	do("GET", "/galene-api/v0/.stats")
	do("GET", "/galene-api/v0/.groups/")
	do("PUT", "/galene-api/v0/.groups/test/")

	f, err := os.Create(filepath.Join(group.Directory, "test.json"))
	if err != nil {
		t.Fatalf("Create(test.json): %v", err)
	}
	f.WriteString(`{
            "users": {"jch": {"permissions": "present", "password": "pw"}}
        }\n`)
	f.Close()

	do("PUT", "/galene-api/v0/.groups/test/")
	do("DELETE", "/galene-api/v0/.groups/test/")
	do("GET", "/galene-api/v0/.groups/test/.users/")
	do("GET", "/galene-api/v0/.groups/test/.users/jch")
	do("GET", "/galene-api/v0/.groups/test/.users/jch")
	do("PUT", "/galene-api/v0/.groups/test/.users/jch")
	do("DELETE", "/galene-api/v0/.groups/test/.users/jch")
	do("GET", "/galene-api/v0/.groups/test/.users/not-jch")
	do("PUT", "/galene-api/v0/.groups/test/.users/not-jch")
	do("PUT", "/galene-api/v0/.groups/test/.users/jch/.password")
	do("POST", "/galene-api/v0/.groups/test/.users/jch/.password")
	do("GET", "/galene-api/v0/.groups/test/.tokens/")
	do("POST", "/galene-api/v0/.groups/test/.tokens/")
	do("GET", "/galene-api/v0/.groups/test/.tokens/token")
	do("PUT", "/galene-api/v0/.groups/test/.tokens/token")
	do("DELETE", "/galene-api/v0/.groups/test/.tokens/token")
}

func TestRecordingEndpointAuthorization(t *testing.T) {
	oldDirectory, oldDataDirectory := group.Directory, group.DataDirectory
	dir, dataDir := t.TempDir(), t.TempDir()
	group.Directory, group.DataDirectory = dir, dataDir
	t.Cleanup(func() {
		group.Directory, group.DataDirectory = oldDirectory, oldDataDirectory
	})
	if err := os.WriteFile(filepath.Join(dataDir, "config.json"), []byte("{}\n"), 0600); err != nil {
		t.Fatal(err)
	}

	name := fmt.Sprintf("recording-auth-%d", time.Now().UnixNano())
	secret := []byte("0123456789abcdef0123456789abcdef")
	key := base64.RawURLEncoding.EncodeToString(secret)
	description := fmt.Sprintf(`{
		"allow-recording": true,
		"authKeys": [{"kty":"oct", "alg":"HS256", "kid":"test", "k":%q}],
		"users": {
			"teacher": {"password":"pw", "permissions":["record"]},
			"student": {"password":"pw", "permissions":["present"]}
		}
	}`, key)
	if err := os.WriteFile(filepath.Join(dir, name+".json"), []byte(description), 0600); err != nil {
		t.Fatal(err)
	}

	conf, err := group.GetConfiguration()
	if err != nil {
		t.Fatal(err)
	}
	host := conf.CanonicalHost
	if host == "" {
		host = "localhost"
	}
	claims := jwt.MapClaims{
		"sub":         "portal-class-controller",
		"aud":         "https://" + host + "/group/" + name + "/",
		"permissions": []string{"record"},
		"iat":         time.Now().Unix(),
		"exp":         time.Now().Add(time.Minute).Unix(),
	}
	unsigned := jwt.NewWithClaims(jwt.SigningMethodHS256, claims)
	unsigned.Header["kid"] = "test"
	bearer, err := unsigned.SignedString(secret)
	if err != nil {
		t.Fatal(err)
	}

	request := func(method, username, password, authorization string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method,
			"/galene-api/v0/.groups/"+name+"/.recording", nil)
		if username != "" {
			req.SetBasicAuth(username, password)
		}
		if authorization != "" {
			req.Header.Set("Authorization", authorization)
		}
		recorder := httptest.NewRecorder()
		apiHandler(recorder, req)
		return recorder
	}

	for _, test := range []struct {
		name          string
		method        string
		username      string
		password      string
		authorization string
		want          int
	}{
		{name: "record user", method: http.MethodPost, username: "teacher", password: "pw", want: http.StatusNoContent},
		{name: "record bearer", method: http.MethodPost, authorization: "Bearer " + bearer, want: http.StatusNoContent},
		{name: "repeated stop", method: http.MethodPost, authorization: "Bearer " + bearer, want: http.StatusNoContent},
		{name: "student denied", method: http.MethodPost, username: "student", password: "pw", want: http.StatusUnauthorized},
		{name: "anonymous denied", method: http.MethodPost, want: http.StatusUnauthorized},
		{name: "wrong method", method: http.MethodGet, authorization: "Bearer " + bearer, want: http.StatusMethodNotAllowed},
	} {
		t.Run(test.name, func(t *testing.T) {
			recorder := request(test.method, test.username, test.password, test.authorization)
			if recorder.Code != test.want {
				t.Fatalf("got %d, want %d: %s", recorder.Code, test.want, recorder.Body.String())
			}
		})
	}
}
